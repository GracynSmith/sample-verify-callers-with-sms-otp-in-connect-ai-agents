# AI-Agent-Caller-OTP-Verify helper: custom resource actions for the steps of the
# scripts that have no native CloudFormation resource type.
# Contract: every invocation sends exactly one response (SUCCESS or FAILED with the
# real error text) before the Lambda deadline. Deletes treat not-found as done.
# Update rule: id_fn(c) computes the physical ID. If it differs from the ID CloudFormation
# holds, the update runs the create path (CloudFormation then sends Delete for the old ID).
# Otherwise update_fn(c, old_props) runs.
import json
import logging
import os
import threading
import time
import traceback
import urllib.request
from datetime import datetime, timezone

import boto3
import botocore
from botocore.exceptions import BotoCoreError, ClientError, ParamValidationError

LOG = logging.getLogger()
LOG.setLevel(logging.INFO)
REGION = os.environ.get('AWS_REGION', 'us-east-1')
THROTTLE = ('ThrottlingException', 'TooManyRequestsException')
NOT_FOUND = ('ResourceNotFoundException', 'NoSuchBucket', 'NoSuchKey', 'NotFoundException', 'NotFound',
             'NoSuchEntity')
PROJECT_TAG = {'project': 'otp-verify-sample'}
DEFAULT_MODEL_ID = 'global.anthropic.claude-haiku-4-5-20251001-v1:0'
SP_PERMISSIONS = ['BasicAgentAccess', 'CustomerProfiles.View', 'Wisdom.View', 'ContactFlowModules.Execute']
LEX_INTENT_NAME = 'AmazonQinConnect'
LEX_INTENT_SIGNATURE = 'AMAZON.QInConnectIntent'
_CLIENTS = {}

LOG.info('cold start: boto3 %s botocore %s', boto3.__version__, botocore.__version__)


class Fatal(Exception):
    """A non-retryable failure with a message meant for the stack event."""


# ------------------------------------------------------------------ constants for the agent
# Tool schemas and instruction text copied from 07-ai-agent.sh.
COMPLETE_ESCALATE_TOOLS = [
    {'toolName': 'Complete', 'toolType': 'RETURN_TO_CONTROL',
     'description': 'End the conversation when the caller has no more questions',
     'instruction': {'instruction': 'Use only after confirming the caller has no more questions.'},
     'inputSchema': {'type': 'object', 'properties': {
         'reason': {'type': 'string', 'description': 'Reason for completion'}}, 'required': ['reason']},
     'userInteractionConfiguration': {'isUserConfirmationRequired': False}},
    {'toolName': 'Escalate', 'toolType': 'RETURN_TO_CONTROL',
     'description': 'Transfer the caller to a human agent',
     'instruction': {'instruction': 'Use for failed verification, a code that cannot be sent or validated, '
                                    'or any request you cannot handle.'},
     'inputSchema': {'type': 'object', 'properties': {
         'reason': {'type': 'string', 'description': 'Reason for escalation'}}, 'required': ['reason']},
     'userInteractionConfiguration': {'isUserConfirmationRequired': False}},
]
DEFAULT_TOOL_INSTRUCTIONS = {
    'VerifyCustomer': 'Step 1. Call after the caller gives an account number and date of birth. Send '
                      'accountNumber (digits only) and dateOfBirth in MM-DD-YYYY. Branch on '
                      'verificationStatus: verified = go to GenerateAndSendOTP; not_found or '
                      'verification_failed = let the caller try once more, then Escalate.',
    'GenerateAndSendOTP': 'Step 2. Call only after VerifyCustomer returned verified on this call. Takes no '
                          'input. On SUCCESS tell the caller a six-digit code was texted to the number ending '
                          'in the last four digits of otp_masked_number, then ask them to enter it on the '
                          'keypad. On FAILED, Escalate.',
    'ValidateOTP': 'Step 3. Call with inputCode = the six digits the caller entered. VERIFIED = the caller is '
                   'verified; share only the account details this tool returned. INVALID = ask again. EXPIRED '
                   'or MAX_ATTEMPTS_EXCEEDED = offer one new code via GenerateAndSendOTP, then Escalate.',
}

# Runtime members the helper depends on (plan section 1.8).
CAPABILITIES = (
    ('connect', 'CreateContactFlowModule', 'ExternalInvocationConfiguration'),
    ('connect', 'CreateContactFlowModule', 'Settings'),
    ('connect', 'CreateSecurityProfile', 'AllowedFlowModules'),
    ('connect', 'CreateContactFlowModuleAlias', 'AliasName'),
    ('qconnect', 'CreateAIAgent', 'configuration'),
    ('qconnect', 'CreateAIPrompt', 'templateConfiguration'),
    ('lexv2-models', 'CreateIntent', 'qInConnectIntentConfiguration'),
    ('customer-profiles', 'PutIntegration', 'FlowDefinition'),
)

# IAM actions each custom resource action calls with the helper role. Entries with the wisdom:
# prefix must be granted under BOTH wisdom: and qconnect: (see all_iam_actions). checks.py
# verifies the template role policy against all_iam_actions().
PERMISSIONS_BY_ACTION = {
    'Discover': [
        'connect:DescribeInstance', 'connect:ListQueues', 'connect:ListPhoneNumbersV2',
        'connect:ListIntegrationAssociations', 'connect:ListContactFlowModules', 'connect:ListContactFlows',
        'connect:ListSecurityProfiles', 'profile:ListAccountIntegrations', 'profile:GetDomain',
        'sms-voice:DescribeNotifyConfigurations', 'dynamodb:DescribeTable'],
    'EmptyBucket': ['s3:ListBucket', 's3:ListBucketVersions', 's3:DeleteObject', 's3:DeleteObjectVersion'],
    'PutS3Object': ['s3:PutObject', 's3:DeleteObject'],
    'AppFlowIntegration': [
        'profile:PutIntegration', 'profile:GetIntegration', 'profile:ListIntegrations',
        'profile:DeleteIntegration', 'appflow:CreateFlow', 'appflow:StartFlow', 'appflow:DescribeFlow',
        'appflow:DeleteFlow', 'appflow:TagResource', 'appflow:UseConnectorProfile',
        's3:GetBucketPolicy', 's3:ListBucket', 's3:GetBucketLocation', 's3:GetBucketAcl',
        's3:ListAllMyBuckets', 's3:GetObject', 'kms:GenerateDataKey', 'kms:Decrypt', 'kms:DescribeKey',
        'kms:CreateGrant', 'kms:ListGrants', 'iam:CreateServiceLinkedRole'],
    'SeedProfileWait': ['profile:SearchProfiles', 'appflow:DescribeFlowExecutionRecords'],
    'Pipe': [
        'pipes:CreatePipe', 'pipes:DescribePipe', 'pipes:UpdatePipe', 'pipes:DeletePipe', 'pipes:TagResource',
        'iam:PassRole', 'kinesis:DescribeStream', 'kinesis:DescribeStreamSummary'],
    'EventIntegration': [
        'app-integrations:CreateEventIntegration', 'app-integrations:GetEventIntegration',
        'app-integrations:DeleteEventIntegration', 'app-integrations:ListEventIntegrationAssociations',
        'app-integrations:CreateEventIntegrationAssociation',
        'app-integrations:DeleteEventIntegrationAssociation', 'app-integrations:TagResource',
        'events:ListRules', 'iam:CreateServiceLinkedRole'],
    'BucketNotification': ['s3:PutBucketNotification', 's3:GetBucketNotification'],
    'LambdaAssociation': [
        'connect:ListLambdaFunctions', 'connect:AssociateLambdaFunction', 'connect:DisassociateLambdaFunction',
        'lambda:AddPermission', 'lambda:RemovePermission', 'lambda:GetPolicy', 'lambda:GetFunction'],
    'FlowModuleTool': [
        'connect:CreateContactFlowModule', 'connect:DescribeContactFlowModule',
        'connect:UpdateContactFlowModule', 'connect:UpdateContactFlowModuleContent',
        'connect:DeleteContactFlowModule', 'connect:CreateContactFlowModuleVersion',
        'connect:CreateContactFlowModuleAlias', 'connect:UpdateContactFlowModuleAlias',
        'connect:DeleteContactFlowModuleAlias', 'connect:ListContactFlowModuleAliases',
        'connect:TagResource'],
    'QConnectAssistant': [
        'wisdom:CreateAssistant', 'wisdom:GetAssistant', 'wisdom:ListAssistants', 'wisdom:DeleteAssistant',
        'wisdom:TagResource', 'connect:CreateIntegrationAssociation', 'connect:DeleteIntegrationAssociation',
        'connect:ListIntegrationAssociations', 'iam:CreateServiceLinkedRole',
        # Connect edits its service-linked role's policy with the caller's credentials on link/unlink.
        'iam:PutRolePolicy', 'iam:DeleteRolePolicy', 'iam:GetRolePolicy', 'iam:AttachRolePolicy', 'iam:DetachRolePolicy'],
    'AIPrompt': [
        'wisdom:CreateAIPrompt', 'wisdom:UpdateAIPrompt', 'wisdom:DeleteAIPrompt', 'wisdom:GetAIPrompt',
        'wisdom:ListAIPrompts', 'wisdom:CreateAIPromptVersion', 'wisdom:ListAIPromptVersions'],
    'AIAgentSecurityProfile': [
        'connect:CreateSecurityProfile', 'connect:UpdateSecurityProfile', 'connect:DeleteSecurityProfile',
        'connect:ListSecurityProfiles', 'connect:DescribeSecurityProfile', 'connect:TagResource'],
    'AIAgent': [
        'wisdom:CreateAIAgent', 'wisdom:UpdateAIAgent', 'wisdom:DeleteAIAgent', 'wisdom:GetAIAgent',
        'wisdom:ListAIAgents', 'wisdom:CreateAIAgentVersion', 'wisdom:ListAIAgentVersions',
        'connect:DescribeContactFlowModule', 'connect:AssociateSecurityProfiles',
        'connect:DisassociateSecurityProfiles', 'connect:ListEntitySecurityProfiles',
        # CreateAIAgent checks the flow module tools with the CALLER's credentials (live, Dec 2026:
        # AccessDenied "Insufficient permissions to get flow module list", CloudTrail SearchContactFlowModules).
        'connect:SearchContactFlowModules'],
    'LexBot': [
        'lex:CreateBot', 'lex:DescribeBot', 'lex:UpdateBot', 'lex:DeleteBot', 'lex:ListBots',
        'lex:CreateBotLocale', 'lex:DescribeBotLocale', 'lex:BuildBotLocale', 'lex:CreateIntent',
        'lex:UpdateIntent', 'lex:ListIntents', 'lex:CreateBotVersion', 'lex:DescribeBotVersion',
        'lex:CreateBotAlias', 'lex:UpdateBotAlias', 'lex:DescribeBotAlias', 'lex:ListBotAliases',
        'lex:TagResource', 'connect:AssociateBot', 'connect:DisassociateBot', 'connect:ListBots',
        'iam:PassRole'],
    'ContactFlow': [
        'connect:CreateContactFlow', 'connect:UpdateContactFlowContent', 'connect:DeleteContactFlow',
        'connect:DescribeContactFlow', 'connect:ListContactFlows', 'connect:ListFlowAssociations',
        'connect:DisassociatePhoneNumberContactFlow', 'connect:TagResource'],
    'PhoneNumberFlow': [
        'connect:ListFlowAssociations', 'connect:AssociatePhoneNumberContactFlow',
        'connect:DisassociatePhoneNumberContactFlow', 'connect:DescribeContactFlow',
        'connect:DescribePhoneNumber'],
}


def all_iam_actions():
    """Every IAM action the helper needs, with wisdom: entries repeated under qconnect:."""
    out = set()
    for actions in PERMISSIONS_BY_ACTION.values():
        for a in actions:
            out.add(a)
            if a.startswith('wisdom:'):
                out.add('qconnect:' + a.split(':', 1)[1])
    return sorted(out)


# ------------------------------------------------------------------ errors
def code_and_msg(e):
    if isinstance(e, ClientError):
        return e.response.get('Error', {}).get('Code', ''), str(e)
    return type(e).__name__, str(e)


def is_not_found(e):
    if isinstance(e, ClientError):
        code = e.response.get('Error', {}).get('Code', '')
        status = e.response.get('ResponseMetadata', {}).get('HTTPStatusCode')
        return code in NOT_FOUND or status == 404
    return False


# ------------------------------------------------------------------ response
def _http_put(url, body):
    req = urllib.request.Request(url, data=body, method='PUT',
                                 headers={'Content-Type': '', 'Content-Length': str(len(body))})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status


def send(event, context, state, status, reason, physical_id, data=None):
    with state['lock']:
        if state['sent']:
            return False
        state['sent'] = True
        suffix = ' (see CloudWatch log stream %s)' % getattr(context, 'log_stream_name', '?')
        reason = (reason or '')[:2000] + suffix
        body = {
            'Status': status,
            'Reason': reason,
            'PhysicalResourceId': physical_id or event.get('LogicalResourceId', 'resource'),
            'StackId': event.get('StackId'),
            'RequestId': event.get('RequestId'),
            'LogicalResourceId': event.get('LogicalResourceId'),
            'NoEcho': False,
            'Data': data or {},
        }
        raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
        if len(raw) > 4000:
            body['Data'] = {}
            body['Reason'] = reason[:1000] + suffix
            raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
        LOG.info('response %s %s id=%s', status, event.get('LogicalResourceId'), body['PhysicalResourceId'])
        for attempt in range(3):
            try:
                _http_put(event['ResponseURL'], raw)
                return True
            except Exception as e:  # network trouble: retry, never raise out of send
                LOG.warning('response PUT attempt %d failed: %s', attempt + 1, e)
                if attempt < 2:
                    time.sleep(2)
        return False


def fail_reason(action, rtype, e):
    return '%s %s failed: %s: %s' % (action, rtype, type(e).__name__, e)


# ------------------------------------------------------------------ context
class Ctx(object):
    def __init__(self, event, context, props=None):
        self.event = event
        self.context = context
        self.props = event.get('ResourceProperties') or {} if props is None else props
        self.old = event.get('OldResourceProperties') or {}
        self.action = self.props.get('Action', '')
        self.rtype = event.get('RequestType', '')
        self.logical_id = event.get('LogicalResourceId', '')
        parts = (getattr(context, 'invoked_function_arn', '') or '').split(':')
        self.account = parts[4] if len(parts) > 4 else ''
        self.region = parts[3] if len(parts) > 3 and parts[3] else REGION

    def as_old(self):
        """The same context with the previous properties (for deleting what an update replaces)."""
        return Ctx(self.event, self.context, props=self.old)

    def remaining(self):
        return self.context.get_remaining_time_in_millis() / 1000.0

    def s(self, key):
        v = self.props.get(key)
        if not isinstance(v, str) or not v:
            raise Fatal("Missing/invalid property '%s' for %s" % (key, self.action))
        return v

    def o(self, key, default=''):
        v = self.props.get(key)
        return default if v is None else v

    def i(self, key, default=None):
        v = self.props.get(key)
        if v is None and default is not None:
            return default
        try:
            return int(v)
        except (ValueError, TypeError):
            raise Fatal("Missing/invalid property '%s' for %s" % (key, self.action))

    def lst(self, key):
        v = self.props.get(key)
        if not isinstance(v, list) or not v or not all(isinstance(x, str) and x for x in v):
            raise Fatal("Missing/invalid property '%s' for %s" % (key, self.action))
        return v

    def old_pid(self):
        return self.event.get('PhysicalResourceId') or ''

    def arn(self, service, resource):
        return 'arn:aws:%s:%s:%s:%s' % (service, self.region, self.account, resource)

    def instance_arn(self):
        return self.arn('connect', 'instance/%s' % self.s('InstanceId'))


def stable_id(c, keys, provisional):
    """On Update with unchanged identity properties keep the held ID, else a provisional one."""
    if c.rtype == 'Update':
        held = c.old_pid()
        if held and not held.startswith('new:') and all(c.old.get(k) == c.props.get(k) for k in keys):
            return held
    return provisional


def provisional_id(c):
    return 'new:%s:%s' % (c.action, c.logical_id)


# ------------------------------------------------------------------ SDK helpers
def client(service):
    if service not in _CLIENTS:
        _CLIENTS[service] = boto3.client(service, region_name=REGION)
    return _CLIENTS[service]


def pages(fn, key, token='NextToken', **kw):
    out = []
    tok = None
    while True:
        args = dict(kw)
        if tok:
            args[token] = tok
        resp = fn(**args)
        out.extend(resp.get(key) or [])
        tok = resp.get(token)
        if not tok:
            return out


def with_throttle(fn, deadline):
    for n in range(6):
        try:
            return fn()
        except ClientError as e:
            code, _ = code_and_msg(e)
            if code not in THROTTLE or n == 5:
                raise
            pause = 2 ** n
            if time.time() + pause > deadline:
                raise
            LOG.warning('throttled (%s), retry %d in %d s', code, n + 1, pause)
            time.sleep(pause)


def retry(fn, tries, pause, should_retry, what):
    """Call fn until it works. should_retry(code, msg) says whether an error is worth another try."""
    for attempt in range(tries):
        try:
            return fn()
        except ClientError as e:
            code, msg = code_and_msg(e)
            if attempt == tries - 1 or not should_retry(code, msg):
                raise
            LOG.warning('%s not ready (attempt %d of %d), waiting %d s: %s', what, attempt + 1, tries, pause, msg)
            time.sleep(pause)


def wait_for(desc, probe, is_ok, is_bad, timeout, interval=5):
    """probe() returns (status, response). Fatal on a bad status or on timeout."""
    end = time.time() + timeout
    last = None
    while True:
        status, resp = probe()
        last = status
        if is_ok(status):
            return resp
        if is_bad(status, resp):
            raise Fatal('%s reached %s: %s' % (desc, status, _reason_of(resp)))
        if time.time() + interval > end:
            raise Fatal('timed out after %d s waiting for %s (last status %s)' % (timeout, desc, last))
        time.sleep(interval)


def _reason_of(resp):
    if not isinstance(resp, dict):
        return ''
    for k in ('StateReason', 'failureReasons', 'FailureReasons'):
        if resp.get(k):
            return json.dumps(resp[k])[:800]
    return ''


def wait_gone(desc, probe, timeout, interval=5):
    """probe() raises a not-found error once the thing is gone."""
    end = time.time() + timeout
    while True:
        try:
            probe()
        except ClientError as e:
            if is_not_found(e):
                return
            raise
        if time.time() + interval > end:
            raise Fatal('timed out after %d s waiting for %s to be deleted' % (timeout, desc))
        time.sleep(interval)


def tolerate_not_found(fn, what=''):
    try:
        return fn()
    except ClientError as e:
        if is_not_found(e):
            LOG.warning('%s already gone: %s', what, e)
            return None
        raise


def _best_effort(fn, what=''):
    """Run a cleanup call that must never fail the delete (missing API in the runtime, any ClientError)."""
    try:
        return fn()
    except (ClientError, AttributeError, TypeError, ValueError) as e:
        LOG.warning('%s skipped: %s', what, e)
        return None


def noop(c, old=None):
    return None


def _version_of(resp):
    resp = resp or {}
    v = resp.get('versionNumber')
    if v is None:
        v = (resp.get('aiPrompt') or resp.get('aiAgent') or {}).get('versionNumber')
    if v is None:
        raise Fatal('no version number in the response: %s' % json.dumps(resp, default=str)[:300])
    return str(v)


# ------------------------------------------------------------------ Discover
def _operation_members(service, op):
    shape = client(service).meta.service_model.operation_model(op).input_shape
    return list(shape.members) if shape is not None else []


def capability_guard():
    missing = []
    for service, op, member in CAPABILITIES:
        try:
            ok = member in _operation_members(service, op)
        except Exception as e:  # unknown service or operation in this boto3
            LOG.warning('capability check %s.%s failed: %s', service, op, e)
            ok = False
        if not ok:
            missing.append('%s %s.%s' % (service, op, member))
    if missing:
        raise Fatal('The Lambda runtime boto3 %s is too old for this template. Missing members: %s. '
                    'Deploy in a Region whose Lambda python3.12 runtime has a newer boto3.'
                    % (boto3.__version__, '; '.join(missing)))


def parse_instance(c, value):
    """Return (instance id, instance ARN) from a UUID or an instance ARN of this Region and account."""
    if value.startswith('arn:'):
        parts = value.split(':', 5)
        if len(parts) < 6 or parts[2] != 'connect' or not parts[5].startswith('instance/'):
            raise Fatal('ConnectInstance is not an Amazon Connect instance ARN: %s' % value)
        if parts[3] != c.region or parts[4] != c.account:
            raise Fatal('ConnectInstance ARN is for Region %s account %s, but this stack runs in Region %s '
                        'account %s. Use an instance in the stack Region and account.'
                        % (parts[3], parts[4], c.region, c.account))
        iid = parts[5].split('/')[1]
    else:
        iid = value
    if not iid:
        raise Fatal('ConnectInstance is empty')
    return iid, c.arn('connect', 'instance/%s' % iid)


def discover_id(c):
    iid, _ = parse_instance(c, c.s('ConnectInstance'))
    return 'Discover:%s' % iid


def _suffix(c):
    s = c.o('DeploymentSuffix')
    return '-%s' % s if s else ''


def _first_page_names(items, key='Name'):
    return sorted(i.get(key, '') for i in items)[:20]


def _validate(c, check_conflicts):
    capability_guard()
    iid, iarn = parse_instance(c, c.s('ConnectInstance'))
    conn = client('connect')
    cp = client('customer-profiles')
    inst = conn.describe_instance(InstanceId=iid).get('Instance') or {}
    if inst.get('InstanceStatus') != 'ACTIVE':
        raise Fatal('Connect instance %s is not ACTIVE (status %s)' % (iid, inst.get('InstanceStatus')))
    try:
        items = cp.list_account_integrations(Uri=iarn).get('Items') or []
    except ClientError as e:
        if not is_not_found(e):
            raise
        items = []
    if not items or not items[0].get('DomainName'):
        raise Fatal('Amazon Connect instance %s has no Customer Profiles domain. In the Connect console open '
                    'Customer profiles, enable it for the instance, then deploy again.' % iid)
    domain = items[0]['DomainName']
    key = (cp.get_domain(DomainName=domain).get('DefaultEncryptionKey') or '')
    queues = pages(conn.list_queues, 'QueueSummaryList', InstanceId=iid, QueueTypes=['STANDARD'])
    qname = c.s('WorkingQueueName')
    queue = next((q for q in queues if q.get('Name') == qname), None)
    if not queue:
        raise Fatal("Queue '%s' not found on instance %s. Standard queues found (up to 20): %s"
                    % (qname, iid, ', '.join(_first_page_names(queues)) or 'none'))
    assoc = pages(conn.list_integration_associations, 'IntegrationAssociationSummaryList',
                  InstanceId=iid, IntegrationType='WISDOM_ASSISTANT')
    assistant_arn = assoc[0].get('IntegrationArn', '') if assoc else ''
    assistant_id = assistant_arn.rsplit('/', 1)[-1] if assistant_arn else ''
    phone_id = ''
    phone = c.o('PhoneNumber')
    if phone:
        nums = pages(conn.list_phone_numbers_v2, 'ListPhoneNumbersSummaryList', TargetArn=iarn)
        match = next((n for n in nums if n.get('PhoneNumber') == phone), None)
        if not match:
            raise Fatal('Phone number %s is not claimed on instance %s. Claimed numbers (up to 20): %s'
                        % (phone, iid, ', '.join(sorted(n.get('PhoneNumber', '') for n in nums)[:20]) or 'none'))
        phone_id = match.get('PhoneNumberId', '')
    nc = c.s('NotifyConfiguration')
    nc_id = nc.rsplit('/', 1)[-1]
    sms = client('pinpoint-sms-voice-v2')
    if hasattr(sms, 'describe_notify_configurations'):
        try:
            cfgs = sms.describe_notify_configurations(NotifyConfigurationIds=[nc_id]).get('NotifyConfigurations') or []
        except ClientError as e:
            if is_not_found(e):
                raise Fatal('Notify configuration %s was not found in this Region' % nc_id)
            raise
        except Exception as e:  # shape unknown to this boto3: carry on
            LOG.warning('Notify configuration check skipped: %s', e)
            cfgs = None
        if cfgs is not None:
            status = cfgs[0].get('Status') if cfgs else None
            if status != 'ACTIVE':
                raise Fatal('Notify configuration %s is not ACTIVE (status %s)' % (nc_id, status))
    else:
        LOG.info('boto3 has no describe_notify_configurations; Notify configuration not checked')
    if check_conflicts:
        sfx = _suffix(c)
        hint = ' already exists. Set DeploymentSuffix to a short value so this stack uses its own names.'
        try:
            client('dynamodb').describe_table(TableName='OTP_Store%s' % sfx)
            raise Fatal('DynamoDB table OTP_Store%s%s' % (sfx, hint))
        except ClientError as e:
            if not is_not_found(e):
                raise
        mods = {m.get('Name') for m in pages(conn.list_contact_flow_modules, 'ContactFlowModulesSummaryList',
                                             InstanceId=iid, ContactFlowModuleState='ACTIVE')}
        for base in ('VerifyCustomer', 'GenerateAndSendOTP', 'ValidateOTP'):
            if base + sfx in mods:
                raise Fatal('Flow module %s%s%s' % (base, sfx, hint))
        flows = {f.get('Name') for f in pages(conn.list_contact_flows, 'ContactFlowSummaryList', InstanceId=iid)}
        if 'OTP-Verify-Inbound-Voice%s' % sfx in flows:
            raise Fatal('Contact flow OTP-Verify-Inbound-Voice%s%s' % (sfx, hint))
        sps = {s.get('Name') for s in pages(conn.list_security_profiles, 'SecurityProfileSummaryList',
                                            InstanceId=iid)}
        if 'otp-notify-ai-agent-otp%s' % sfx in sps:
            raise Fatal('Security profile otp-notify-ai-agent-otp%s%s' % (sfx, hint))
    return {'InstanceId': iid, 'InstanceArn': iarn, 'ProfilesDomain': domain, 'DomainKmsKeyArn': key,
            'QueueId': queue.get('Id', ''), 'QueueArn': queue.get('Arn', ''), 'AssistantId': assistant_id,
            'AssistantArn': assistant_arn, 'PhoneNumberId': phone_id, 'NotifyConfigId': nc_id}


def discover_create(c):
    return _validate(c, check_conflicts=(c.rtype == 'Create'))


def discover_update(c, old):
    return _validate(c, check_conflicts=False)


# ------------------------------------------------------------------ EmptyBucket
def empty_bucket_id(c):
    return 'EmptyBucket:%s' % c.s('BucketName')


def empty_bucket(s3, bucket):
    def delete_batch(objs):
        for i in range(0, len(objs), 1000):
            resp = s3.delete_objects(Bucket=bucket, Delete={'Objects': objs[i:i + 1000], 'Quiet': True})
            errs = resp.get('Errors') or []
            if errs:
                raise Fatal('delete_objects errors on %s: %s' % (bucket, json.dumps(errs)[:1500]))
    try:
        objs = []
        kw = {'Bucket': bucket}
        while True:
            resp = s3.list_object_versions(**kw)
            for v in (resp.get('Versions') or []) + (resp.get('DeleteMarkers') or []):
                objs.append({'Key': v['Key'], 'VersionId': v['VersionId']})
            if not resp.get('IsTruncated'):
                break
            kw = {'Bucket': bucket, 'KeyMarker': resp.get('NextKeyMarker')}
            if resp.get('NextVersionIdMarker'):
                kw['VersionIdMarker'] = resp['NextVersionIdMarker']
        delete_batch(objs)
        objs = []
        kw = {'Bucket': bucket}
        while True:
            resp = s3.list_objects_v2(**kw)
            objs.extend({'Key': o['Key']} for o in (resp.get('Contents') or []))
            if not resp.get('IsTruncated'):
                break
            kw = {'Bucket': bucket, 'ContinuationToken': resp['NextContinuationToken']}
        delete_batch(objs)
    except ClientError as e:
        if is_not_found(e):
            LOG.warning('bucket already gone: %s', e)
            return
        raise


def empty_bucket_delete(c):
    empty_bucket(client('s3'), c.s('BucketName'))


# ------------------------------------------------------------------ PutS3Object
def s3_object_id(c):
    return 's3://%s/%s' % (c.s('BucketName'), c.s('Key'))


def s3_object_put(c):
    client('s3').put_object(Bucket=c.s('BucketName'), Key=c.s('Key'), Body=c.s('Body').encode('utf-8'),
                            ContentType=c.o('ContentType', 'text/csv'))
    return {}


def s3_object_update(c, old):
    return s3_object_put(c)


def s3_object_delete(c):
    tolerate_not_found(lambda: client('s3').delete_object(Bucket=c.s('BucketName'), Key=c.s('Key')), 'object')


# ------------------------------------------------------------------ AppFlowIntegration
FLOW_KEYS = ('DomainName', 'ObjectTypeName', 'FlowName', 'FlowDescription', 'DomainKmsKeyArn', 'StackKmsKeyArn',
             'BucketName', 'BucketPrefix', 'Columns', 'ScheduleExpression', 'DataPullMode', 'FirstExecutionFrom',
             'StartDelaySeconds')


def appflow_id(c):
    return 'arn:aws:appflow:%s:%s:flow/%s' % (c.region, c.account, c.s('FlowName'))


def _integrations(domain):
    def page(**kw):
        return client('customer-profiles').list_integrations(**kw)
    try:
        return pages(page, 'Items', DomainName=domain, IncludeHidden=True)
    except ClientError as e:
        if is_not_found(e):
            return []
        raise


def _flow_exists(flow):
    try:
        client('appflow').describe_flow(flowName=flow)
        return True
    except ClientError as e:
        if is_not_found(e):
            return False
        raise


def appflow_create(c):
    domain, otn, flow = c.s('DomainName'), c.s('ObjectTypeName'), c.s('FlowName')
    kms = c.o('DomainKmsKeyArn') or c.s('StackKmsKeyArn')
    bucket, prefix = c.s('BucketName'), c.s('BucketPrefix')
    cols = c.lst('Columns')
    uri = appflow_id(c)
    cp = client('customer-profiles')
    have_int = any(i.get('Uri') == uri for i in _integrations(domain))
    have_flow = _flow_exists(flow)
    if have_int and not have_flow:
        LOG.warning('orphan Profiles integration %s (no AppFlow flow): deleting it first', uri)
        tolerate_not_found(lambda: cp.delete_integration(DomainName=domain, Uri=uri), 'integration')
        have_int = False
    if have_int and have_flow:
        LOG.warning('AppFlow integration already present (reusing): %s', uri)
        got = uri
    else:
        tasks = [{'TaskType': 'Filter', 'ConnectorOperator': {'S3': 'PROJECTION'}, 'SourceFields': cols}]
        tasks += [{'TaskType': 'Map', 'ConnectorOperator': {'S3': 'NO_OP'}, 'SourceFields': [col],
                   'DestinationField': col, 'TaskProperties': {}} for col in cols]
        flow_def = {
            'FlowName': flow, 'KmsArn': kms, 'Description': c.o('FlowDescription', 'Caller OTP verify demo CSV import'),
            'TriggerConfig': {'TriggerType': 'Scheduled', 'TriggerProperties': {'Scheduled': {
                'ScheduleExpression': c.o('ScheduleExpression', 'rate(15minutes)'),
                'DataPullMode': c.o('DataPullMode', 'Incremental'),
                'ScheduleStartTime': datetime.fromtimestamp(time.time() + c.i('StartDelaySeconds', 300),
                                                            tz=timezone.utc),
                'FirstExecutionFrom': datetime.fromtimestamp(c.i('FirstExecutionFrom', 1577836800),
                                                             tz=timezone.utc)}}},
            'SourceFlowConfig': {'ConnectorType': 'S3', 'SourceConnectorProperties': {
                'S3': {'BucketName': bucket, 'BucketPrefix': prefix}}},
            'Tasks': tasks,
        }

        def should_retry(code, msg):
            m = msg.lower()
            return code in ('AccessDeniedException', 'BadRequestException') and (
                's3' in m or 'bucket' in m or 'kms' in m or 'generatedatakey' in m)
        resp = retry(lambda: cp.put_integration(DomainName=domain, ObjectTypeName=otn, FlowDefinition=flow_def),
                     6, 10, should_retry, 'put_integration (AppFlow)')
        got = resp.get('Uri', uri)
    try:
        client('appflow').start_flow(flowName=flow)
        started = 'started'
    except (ClientError, BotoCoreError) as e:
        LOG.warning('start_flow failed (non-fatal, the schedule still pulls): %s', e)
        started = ('warn:%s' % e)[:200]
    return {'Uri': got, 'StartFlow': started}


def appflow_update(c, old):
    if all(old.get(k) == c.props.get(k) for k in FLOW_KEYS):
        return {'Uri': appflow_id(c), 'StartFlow': 'unchanged'}
    appflow_delete(c.as_old())
    return appflow_create(c)


def appflow_delete(c):
    domain, flow = c.s('DomainName'), c.s('FlowName')
    tolerate_not_found(lambda: client('customer-profiles').delete_integration(DomainName=domain, Uri=appflow_id(c)),
                       'AppFlow integration')
    if _flow_exists(flow):
        tolerate_not_found(lambda: client('appflow').delete_flow(flowName=flow, forceDelete=True), 'flow')


# ------------------------------------------------------------------ SeedProfileWait
def seed_id(c):
    return 'SeedWait:%s:%s' % (c.s('DomainName'), c.account)


def _last_run_error(flow):
    runs = client('appflow').describe_flow_execution_records(flowName=flow).get('flowExecutions') or []
    if not runs:
        return None
    last = sorted(runs, key=lambda r: str(r.get('startedAt', '')))[-1]
    if last.get('executionStatus') == 'Error':
        return ((last.get('executionResult') or {}).get('errorInfo') or {}).get('executionMessage') or 'no message'
    return None


def seed_wait(c):
    domain, acct, flow = c.s('DomainName'), c.s('AccountNumber'), c.o('FlowName')
    limit = min(780, max(0, c.remaining() - 45))
    end = time.time() + limit
    while True:
        items = client('customer-profiles').search_profiles(DomainName=domain, KeyName='_account',
                                                           Values=[acct]).get('Items') or []
        if items:
            return {'Seeded': 'yes'}
        if flow:
            try:
                err = _last_run_error(flow)
            except (ClientError, BotoCoreError) as e:
                LOG.warning('could not read AppFlow runs: %s', e)
                err = None
            if err:
                raise Fatal('The AppFlow import run %s ended in Error: %s' % (flow, err))
        if time.time() + 20 > end:
            LOG.warning('seed profile %s not visible after %d s; continuing (the first run can take longer)',
                        acct, limit)
            return {'Seeded': 'no'}
        time.sleep(20)


def seed_update(c, old):
    return seed_wait(c)


# ------------------------------------------------------------------ Pipe
def pipe_id(c):
    return c.s('Name')


def _pipe_role_error(code, msg):
    m = msg.lower()
    return code in ('ValidationException', 'ConflictException') and ('role' in m or 'assume' in m)


def _wait_pipe_running(name):
    def probe():
        r = client('pipes').describe_pipe(Name=name)
        return r.get('CurrentState', ''), r
    wait_for('pipe %s to be RUNNING' % name, probe, lambda s: s == 'RUNNING',
             lambda s, r: 'FAILED' in (s or '').upper(), 180)


def pipe_create(c):
    name = c.s('Name')
    pipes = client('pipes')
    try:
        pipes.describe_pipe(Name=name)
        LOG.warning('pipe exists (reusing): %s', name)
    except ClientError as e:
        if not is_not_found(e):
            raise
        retry(lambda: pipes.create_pipe(
            Name=name, RoleArn=c.s('RoleArn'), Source=c.s('SourceArn'),
            SourceParameters={'KinesisStreamParameters': {
                'StartingPosition': c.o('StartingPosition', 'LATEST'), 'BatchSize': c.i('BatchSize', 1)}},
            Target=c.s('TargetArn'), TargetParameters={'InputTemplate': c.s('InputTemplate')}),
            10, 9, _pipe_role_error, 'create_pipe')
    _wait_pipe_running(name)
    return {'Arn': c.arn('pipes', 'pipe/%s' % name)}


def pipe_update(c, old):
    name = c.s('Name')
    pipes = client('pipes')
    retry(lambda: pipes.update_pipe(
        Name=name, RoleArn=c.s('RoleArn'),
        SourceParameters={'KinesisStreamParameters': {'BatchSize': c.i('BatchSize', 1)}},
        TargetParameters={'InputTemplate': c.s('InputTemplate')}), 10, 9, _pipe_role_error, 'update_pipe')
    _wait_pipe_running(name)
    return {'Arn': c.arn('pipes', 'pipe/%s' % name)}


def pipe_delete(c):
    name = c.s('Name')
    pipes = client('pipes')
    try:
        pipes.delete_pipe(Name=name)
    except ClientError as e:
        if is_not_found(e):
            return
        raise
    wait_gone('pipe %s' % name, lambda: pipes.describe_pipe(Name=name), 120)


# ------------------------------------------------------------------ EventIntegration
def ei_id(c):
    return c.s('Name')


def ei_create(c):
    name, src, bus = c.s('Name'), c.s('EventFilterSource'), c.s('EventBridgeBus')
    ai = client('appintegrations')
    try:
        arn = ai.get_event_integration(Name=name)['EventIntegrationArn']
        LOG.warning('event integration exists (reusing): %s', name)
    except ClientError as e:
        if not is_not_found(e):
            raise
        arn = ai.create_event_integration(Name=name, Description=c.o('Description', name),
                                          EventFilter={'Source': src}, EventBridgeBus=bus)['EventIntegrationArn']
    return {'Arn': arn}


def ei_update(c, old):
    return {'Arn': client('appintegrations').get_event_integration(Name=c.s('Name'))['EventIntegrationArn']}


def ei_delete(c):
    name, bus = c.s('Name'), c.s('EventBridgeBus')
    ai = client('appintegrations')
    for attempt in range(5):
        try:
            ai.delete_event_integration(Name=name)
            break
        except ClientError as e:
            if is_not_found(e):
                LOG.warning('event integration already gone: %s', name)
                break
            _, msg = code_and_msg(e)
            if 'EventIntegrationAssociations' not in msg or attempt == 4:
                raise
            LOG.warning('event integration still associated, retry %d in 5 s', attempt + 1)
            time.sleep(5)
    ev = client('events')
    names = []
    for attempt in range(12):
        try:
            names = [r['Name'] for r in ev.list_rules(EventBusName=bus).get('Rules') or []]
        except ClientError as e:
            if is_not_found(e):
                return
            raise
        if not names:
            return
        LOG.info('bus %s still has rules %s (poll %d)', bus, names, attempt + 1)
        if attempt < 11:
            time.sleep(5)
    raise Fatal('event bus %s still has rules after 60 s: %s' % (bus, ', '.join(names)))


# ------------------------------------------------------------------ BucketNotification
def notif_id(c):
    return 'Notification:%s' % c.s('BucketName')


def notif_create(c):
    bucket, arn, events = c.s('BucketName'), c.s('LambdaArn'), c.lst('Events')
    entry = {'LambdaFunctionArn': arn, 'Events': events}
    if c.o('Suffix'):
        entry['Filter'] = {'Key': {'FilterRules': [{'Name': 'suffix', 'Value': c.o('Suffix')}]}}
    cfg = {'LambdaFunctionConfigurations': [entry]}
    s3 = client('s3')

    def should_retry(code, msg):
        return code == 'InvalidArgument' or 'unable to validate' in msg.lower()
    retry(lambda: s3.put_bucket_notification_configuration(Bucket=bucket, NotificationConfiguration=cfg),
          10, 9, should_retry, 'bucket notification')
    return {}


def notif_update(c, old):
    return notif_create(c)


def notif_delete(c):
    # S3 can answer OperationAborted ("A conflicting conditional operation is currently in progress")
    # while other bucket changes settle during a stack delete (live, Dec 2026): retry it.
    tolerate_not_found(lambda: retry(
        lambda: client('s3').put_bucket_notification_configuration(
            Bucket=c.s('BucketName'), NotificationConfiguration={}),
        8, 5, lambda code, msg: code in ('OperationAborted', 'SlowDown'), 'clear bucket notification'), 'bucket')


# ------------------------------------------------------------------ LambdaAssociation
def lambda_assoc_id(c):
    return 'LambdaAssoc:%s' % c.s('InstanceId')


def _associated(iid):
    return set(pages(client('connect').list_lambda_functions, 'LambdaFunctions', InstanceId=iid))


def lambda_assoc_create(c):
    iid = c.s('InstanceId')
    have = _associated(iid)
    for arn in c.lst('FunctionArns'):
        if arn not in have:
            client('connect').associate_lambda_function(InstanceId=iid, FunctionArn=arn)
    return {}


def lambda_assoc_update(c, old):
    iid = c.s('InstanceId')
    new, prev = set(c.lst('FunctionArns')), set(old.get('FunctionArns') or [])
    have = _associated(iid)
    for arn in sorted(new - have):
        client('connect').associate_lambda_function(InstanceId=iid, FunctionArn=arn)
    for arn in sorted(prev - new):
        tolerate_not_found(lambda: client('connect').disassociate_lambda_function(InstanceId=iid, FunctionArn=arn),
                           'lambda association')
    return {}


def lambda_assoc_delete(c):
    iid = c.s('InstanceId')
    for arn in c.lst('FunctionArns'):
        tolerate_not_found(lambda: client('connect').disassociate_lambda_function(InstanceId=iid, FunctionArn=arn),
                           'lambda association')


# ------------------------------------------------------------------ FlowModuleTool
def module_id_fn(c):
    return stable_id(c, ('InstanceId', 'Name'), provisional_id(c))


def _module_doc(c):
    try:
        doc = json.loads(c.s('Content'))
    except ValueError as e:
        raise Fatal('Content is not valid JSON: %s' % e)
    meta = doc.get('Metadata') or {}
    if not meta.get('settings'):
        raise Fatal('Content has no Metadata.settings (needed for the module tool input and result schemas)')
    return doc, meta


def _check_external(conn, iid, mid):
    mod = conn.describe_contact_flow_module(InstanceId=iid, ContactFlowModuleId=mid).get('ContactFlowModule') or {}
    if not (mod.get('ExternalInvocationConfiguration') or {}).get('Enabled'):
        raise Fatal('External invocation (save as tool) is not enabled on module %s' % c_name_of(mod))
    return mod


def c_name_of(mod):
    return mod.get('Name') or mod.get('Id') or '?'


def _publish_module(c, conn, iid, mid):
    ver = conn.create_contact_flow_module_version(
        InstanceId=iid, ContactFlowModuleId=mid, Description='Published by the OTP verify stack')
    version = str(ver.get('Version'))
    aliases = pages(conn.list_contact_flow_module_aliases, 'ContactFlowModuleAliasSummaryList',
                    InstanceId=iid, ContactFlowModuleId=mid)
    alias = next((a for a in aliases if a.get('AliasName') == 'live'), None)
    if alias:
        conn.update_contact_flow_module_alias(InstanceId=iid, ContactFlowModuleId=mid, AliasId=alias['AliasId'],
                                              ContactFlowModuleVersion=int(version))
        alias_id = alias['AliasId']
    else:
        resp = conn.create_contact_flow_module_alias(InstanceId=iid, ContactFlowModuleId=mid, AliasName='live',
                                                     ContactFlowModuleVersion=int(version))
        alias_id = resp.get('AliasId') or resp.get('Id') or ''
        if not alias_id:
            aliases = pages(conn.list_contact_flow_module_aliases, 'ContactFlowModuleAliasSummaryList',
                            InstanceId=iid, ContactFlowModuleId=mid)
            alias_id = next((a['AliasId'] for a in aliases if a.get('AliasName') == 'live'), '')
    return version, alias_id


def _module_delete(conn, iid, mid):
    try:
        aliases = pages(conn.list_contact_flow_module_aliases, 'ContactFlowModuleAliasSummaryList',
                        InstanceId=iid, ContactFlowModuleId=mid)
    except ClientError as e:
        if is_not_found(e):
            return
        raise
    for a in aliases:
        tolerate_not_found(lambda: conn.delete_contact_flow_module_alias(
            InstanceId=iid, ContactFlowModuleId=mid, AliasId=a['AliasId']), 'module alias')

    def in_use(code, msg):
        return code == 'ResourceInUseException' or 'in use' in msg.lower()
    tolerate_not_found(lambda: retry(lambda: conn.delete_contact_flow_module(
        InstanceId=iid, ContactFlowModuleId=mid), 6, 10, in_use, 'delete module'), 'module')


def module_create(c):
    iid, name = c.s('InstanceId'), c.s('Name')
    doc, meta = _module_doc(c)
    conn = client('connect')
    resp = conn.create_contact_flow_module(
        InstanceId=iid, Name=name, Description=(meta.get('description') or name)[:500], Content=c.s('Content'),
        Settings=json.dumps(meta['settings'], separators=(',', ':')),
        ExternalInvocationConfiguration={'Enabled': True}, Tags=dict(PROJECT_TAG))
    mid = resp['Id']
    try:
        mod = _check_external(conn, iid, mid)
        version, alias_id = _publish_module(c, conn, iid, mid)
    except Exception:
        LOG.error('module %s partly created, removing it', mid)
        try:
            _module_delete(conn, iid, mid)
        except Exception as e:  # keep the original error
            LOG.error('cleanup of module %s failed: %s', mid, e)
        raise
    return {'PhysicalResourceId': mid, 'ModuleId': mid, 'ModuleArn': mod.get('Arn') or resp.get('Arn', ''),
            'Version': version, 'AliasId': alias_id}


def module_update(c, old):
    iid, mid = c.s('InstanceId'), c.old_pid()
    doc, meta = _module_doc(c)
    conn = client('connect')
    conn.update_contact_flow_module_content(InstanceId=iid, ContactFlowModuleId=mid, Content=c.s('Content'),
                                            Settings=json.dumps(meta['settings'], separators=(',', ':')))
    mod = _check_external(conn, iid, mid)
    version, alias_id = _publish_module(c, conn, iid, mid)
    return {'ModuleId': mid, 'ModuleArn': mod.get('Arn', ''), 'Version': version, 'AliasId': alias_id}


def module_delete(c):
    _module_delete(client('connect'), c.s('InstanceId'), c.old_pid())


# ------------------------------------------------------------------ QConnectAssistant
def assistant_id_fn(c):
    assistant = c.o('AssistantId')
    held = c.old_pid()
    if c.rtype == 'Update' and held.startswith('assistant:created:'):
        # Discover now reports the assistant this stack created: keep owning it.
        if assistant in ('', held.rsplit(':', 1)[-1]):
            return held
    if assistant:
        return 'assistant:reused:%s' % assistant
    return stable_id(c, ('InstanceId', 'AssistantName'), provisional_id(c))


def assistant_create(c):
    assistant = c.o('AssistantId')
    if assistant:
        return {'AssistantId': assistant, 'AssistantArn': c.arn('wisdom', 'assistant/%s' % assistant),
                'Created': 'no'}
    qc = client('qconnect')
    resp = qc.create_assistant(name=c.s('AssistantName'), type='AGENT',
                               description='Q in Connect assistant for the caller OTP verify sample',
                               tags=dict(PROJECT_TAG))
    a = resp.get('assistant') or {}
    aid = a['assistantId']
    arn = a.get('assistantArn') or c.arn('wisdom', 'assistant/%s' % aid)
    try:
        client('connect').create_integration_association(InstanceId=c.s('InstanceId'),
                                                         IntegrationType='WISDOM_ASSISTANT', IntegrationArn=arn)
    except Exception:
        tolerate_not_found(lambda: qc.delete_assistant(assistantId=aid), 'assistant')
        raise
    return {'PhysicalResourceId': 'assistant:created:%s' % aid, 'AssistantId': aid, 'AssistantArn': arn,
            'Created': 'yes'}


def assistant_update(c, old):
    aid = c.old_pid().rsplit(':', 1)[-1]
    return {'AssistantId': aid, 'AssistantArn': c.arn('wisdom', 'assistant/%s' % aid),
            'Created': 'yes' if c.old_pid().startswith('assistant:created:') else 'no'}


def assistant_delete(c):
    pid = c.old_pid()
    if not pid.startswith('assistant:created:'):
        return
    aid = pid.rsplit(':', 1)[-1]
    arn = c.arn('wisdom', 'assistant/%s' % aid)
    conn = client('connect')
    iid = c.s('InstanceId')
    try:
        assoc = pages(conn.list_integration_associations, 'IntegrationAssociationSummaryList',
                      InstanceId=iid, IntegrationType='WISDOM_ASSISTANT')
    except ClientError as e:
        if not is_not_found(e):
            raise
        assoc = []
    for a in assoc:
        if a.get('IntegrationArn') == arn:
            tolerate_not_found(lambda: conn.delete_integration_association(
                InstanceId=iid, IntegrationAssociationId=a['IntegrationAssociationId']), 'integration association')
    tolerate_not_found(lambda: client('qconnect').delete_assistant(assistantId=aid), 'assistant')


# ------------------------------------------------------------------ AIPrompt
def prompt_id_fn(c):
    return stable_id(c, ('AssistantId', 'Name'), provisional_id(c))


def _prompt_config(c):
    return {'textFullAIPromptEditTemplateConfiguration': {'text': c.s('Text')}}


def _new_prompt_version(qc, aid, pid):
    return _version_of(qc.create_ai_prompt_version(assistantId=aid, aiPromptId=pid))


def _prompt_update_and_version(c, qc, aid, pid):
    qc.update_ai_prompt(assistantId=aid, aiPromptId=pid, visibilityStatus='PUBLISHED',
                        modelId=c.o('ModelId', DEFAULT_MODEL_ID), templateConfiguration=_prompt_config(c))
    version = _new_prompt_version(qc, aid, pid)
    return {'PromptId': pid, 'PromptVersion': version, 'PromptRef': '%s:%s' % (pid, version)}


def prompt_create(c):
    aid, name = c.s('AssistantId'), c.s('Name')
    qc = client('qconnect')
    found = next((p for p in pages(qc.list_ai_prompts, 'aiPromptSummaries', token='nextToken', assistantId=aid)
                  if p.get('name') == name), None)
    if found:
        pid = found['aiPromptId']
        data = _prompt_update_and_version(c, qc, aid, pid)
    else:
        resp = qc.create_ai_prompt(
            assistantId=aid, name=name, type='ORCHESTRATION', templateType='TEXT', apiFormat='MESSAGES',
            modelId=c.o('ModelId', DEFAULT_MODEL_ID), visibilityStatus='PUBLISHED',
            description=c.o('Description', 'Caller OTP verify self-service orchestration prompt'),
            templateConfiguration=_prompt_config(c))
        pid = resp['aiPrompt']['aiPromptId']
        version = _new_prompt_version(qc, aid, pid)
        data = {'PromptId': pid, 'PromptVersion': version, 'PromptRef': '%s:%s' % (pid, version)}
    data['PhysicalResourceId'] = pid
    return data


def prompt_update(c, old):
    return _prompt_update_and_version(c, client('qconnect'), c.s('AssistantId'), c.old_pid())


def _version_numbers(items, summary_key):
    out = []
    for v in items:
        n = v.get('versionNumber')
        if n is None:
            n = (v.get(summary_key) or {}).get('versionNumber')
        if n is not None:
            out.append(str(n))
    return out


def prompt_delete(c):
    aid, pid = c.s('AssistantId'), c.old_pid()
    qc = client('qconnect')
    try:
        versions = _version_numbers(pages(qc.list_ai_prompt_versions, 'aiPromptVersionSummaries', token='nextToken',
                                          assistantId=aid, aiPromptId=pid), 'aiPrompt')
    except ClientError as e:
        if is_not_found(e):
            return
        raise
    # DeleteAIPrompt rejects a qualified id ("Id may not contain any qualifiers", live Dec 2026),
    # and deleting the prompt itself worked with its versions still present. Versions are removed
    # best effort with the version API; any error there is logged and the prompt is deleted anyway.
    for v in versions:
        _best_effort(lambda: qc.delete_ai_prompt_version(assistantId=aid, aiPromptId=pid, versionNumber=int(v)),
                     'prompt version %s' % v)
    tolerate_not_found(lambda: qc.delete_ai_prompt(assistantId=aid, aiPromptId=pid), 'prompt')


# ------------------------------------------------------------------ AIAgentSecurityProfile
def sp_id_fn(c):
    return stable_id(c, ('InstanceId', 'Name'), provisional_id(c))


def _sp_modules(c):
    return [{'FlowModuleId': m, 'Type': 'MCP'} for m in c.lst('FlowModuleIds')]


def sp_create(c):
    iid, name = c.s('InstanceId'), c.s('Name')
    conn = client('connect')
    found = next((s for s in pages(conn.list_security_profiles, 'SecurityProfileSummaryList', InstanceId=iid,
                                   MaxResults=1000) if s.get('Name') == name), None)
    if found:
        sid = found['Id']
        conn.update_security_profile(InstanceId=iid, SecurityProfileId=sid, Permissions=list(SP_PERMISSIONS),
                                     AllowedFlowModules=_sp_modules(c))
    else:
        resp = conn.create_security_profile(
            SecurityProfileName=name, InstanceId=iid, Description=c.o('Description', name)[:250],
            Permissions=list(SP_PERMISSIONS), AllowedFlowModules=_sp_modules(c), Tags=dict(PROJECT_TAG))
        sid = resp['SecurityProfileId']
    return {'PhysicalResourceId': sid, 'SecurityProfileId': sid}


def sp_update(c, old):
    sid = c.old_pid()
    client('connect').update_security_profile(InstanceId=c.s('InstanceId'), SecurityProfileId=sid,
                                              Permissions=list(SP_PERMISSIONS), AllowedFlowModules=_sp_modules(c))
    return {'SecurityProfileId': sid}


def sp_delete(c):
    iid, sid = c.s('InstanceId'), c.old_pid()
    conn = client('connect')
    tolerate_not_found(lambda: retry(
        lambda: conn.delete_security_profile(InstanceId=iid, SecurityProfileId=sid), 6, 10,
        lambda code, msg: code == 'ResourceInUseException', 'delete security profile'), 'security profile')


# ------------------------------------------------------------------ AIAgent
def agent_id_fn(c):
    return stable_id(c, ('InstanceId', 'AssistantId', 'Name'), provisional_id(c))


def _agent_arn(c, aid, agent_id):
    return c.arn('wisdom', 'ai-agent/%s/%s' % (aid, agent_id))


def build_tool_configurations(c, conn):
    iid = c.s('InstanceId')
    tools = json.loads(json.dumps(COMPLETE_ESCALATE_TOOLS))
    for mt in c.props.get('ModuleTools') or []:
        name, mid, ver = mt.get('ToolName'), mt.get('ModuleId'), mt.get('ModuleVersion')
        if not name or not mid or ver in (None, ''):
            raise Fatal('ModuleTools entries need ToolName, ModuleId and ModuleVersion: %s' % json.dumps(mt))
        mod = conn.describe_contact_flow_module(InstanceId=iid, ContactFlowModuleId=mid).get('ContactFlowModule') or {}
        try:
            doc = json.loads(mod.get('Content') or '{}')
        except ValueError:
            doc = {}
        meta = doc.get('Metadata') or {}
        settings = meta.get('settings')
        if not settings:
            try:
                settings = json.loads(mod.get('Settings') or '{}')
            except ValueError:
                settings = {}
        tools.append({
            'toolName': name, 'title': name, 'toolType': 'MODEL_CONTEXT_PROTOCOL',
            'toolId': 'aws_custom_flows__%s_%s' % (mid, ver),
            'description': (meta.get('description') or name)[:4096],
            'instruction': {'instruction': mt.get('Instruction') or DEFAULT_TOOL_INSTRUCTIONS.get(name, ''),
                            'examples': []},
            'overrideInputValues': [],
            'inputSchema': (settings.get('input') or {}).get('schema') or {'type': 'object', 'properties': {}},
            'outputSchema': (settings.get('resultData') or {}).get('schema') or {'type': 'object', 'properties': {}},
            'userInteractionConfiguration': {'isUserConfirmationRequired': False}})
    return tools


def _agent_config(c, conn):
    return {'orchestrationAIAgentConfiguration': {
        'orchestrationAIPromptId': c.s('PromptRef'),
        'connectInstanceArn': c.instance_arn(),
        'locale': c.o('Locale', 'en_US'),
        'toolConfigurations': build_tool_configurations(c, conn)}}


def _link_security_profile(c, conn, arn, version):
    """Link the security profile to the AI agent. The UNQUALIFIED agent ARN is the one a module tool call is
    checked against (live, Dec 2026: with only :$SAVED, :$LATEST and :1 linked, every tool call failed
    'MCP tool call ... failed: Target entity not found'; linking the plain ARN fixed it). That link is required;
    the qualified links match what the console creates and are best effort."""
    sp = [{'Id': c.s('SecurityProfileId')}]
    try:
        conn.associate_security_profiles(InstanceId=c.s('InstanceId'), EntityType='AI_AGENT', EntityArn=arn,
                                         SecurityProfiles=sp)
    except ClientError as e:
        raise Fatal('Linking the security profile to the AI agent %s failed: %s' % (arn, e))
    for suffix in ('$SAVED', '$LATEST', version):
        try:
            conn.associate_security_profiles(InstanceId=c.s('InstanceId'), EntityType='AI_AGENT',
                                             EntityArn='%s:%s' % (arn, suffix), SecurityProfiles=sp)
        except ClientError as e:
            LOG.warning('security profile link for :%s not accepted: %s', suffix, e)


def agent_create(c):
    aid, name = c.s('AssistantId'), c.s('Name')
    qc, conn = client('qconnect'), client('connect')
    config = _agent_config(c, conn)
    found = next((a for a in pages(qc.list_ai_agents, 'aiAgentSummaries', token='nextToken', assistantId=aid)
                  if a.get('name') == name), None)
    created = False
    if found:
        agent_id = found['aiAgentId']
        qc.update_ai_agent(assistantId=aid, aiAgentId=agent_id, visibilityStatus='PUBLISHED', configuration=config)
    else:
        resp = qc.create_ai_agent(
            assistantId=aid, name=name, type='ORCHESTRATION', visibilityStatus='PUBLISHED', configuration=config,
            description=c.o('Description', 'Self-service agent that verifies callers with a knowledge check '
                                           'and an SMS one-time passcode'))
        agent_id = resp['aiAgent']['aiAgentId']
        created = True
    arn = _agent_arn(c, aid, agent_id)
    try:
        version = _version_of(qc.create_ai_agent_version(assistantId=aid, aiAgentId=agent_id))
        _link_security_profile(c, conn, arn, version)
    except Exception:
        if created:
            LOG.error('agent %s partly created, removing it', agent_id)
            try:
                _agent_delete(c, aid, agent_id)
            except Exception as e:  # keep the original error
                LOG.error('cleanup of agent %s failed: %s', agent_id, e)
        raise
    return {'PhysicalResourceId': agent_id, 'AgentId': agent_id, 'AgentArn': arn, 'AgentVersion': version}


def agent_update(c, old):
    aid, agent_id = c.s('AssistantId'), c.old_pid()
    qc, conn = client('qconnect'), client('connect')
    qc.update_ai_agent(assistantId=aid, aiAgentId=agent_id, visibilityStatus='PUBLISHED',
                       configuration=_agent_config(c, conn))
    version = _version_of(qc.create_ai_agent_version(assistantId=aid, aiAgentId=agent_id))
    arn = _agent_arn(c, aid, agent_id)
    _link_security_profile(c, conn, arn, version)
    return {'AgentId': agent_id, 'AgentArn': arn, 'AgentVersion': version}


def _agent_delete(c, aid, agent_id):
    qc, conn = client('qconnect'), client('connect')
    try:
        versions = _version_numbers(pages(qc.list_ai_agent_versions, 'aiAgentVersionSummaries', token='nextToken',
                                          assistantId=aid, aiAgentId=agent_id), 'aiAgent')
    except ClientError as e:
        if is_not_found(e):
            return
        raise
    arn = _agent_arn(c, aid, agent_id)
    sp = c.o('SecurityProfileId')
    if sp:
        # Deleting the agent does not remove security profile associations, and DeleteSecurityProfile
        # then fails with ResourceInUseException. Remove every association first.
        for entity in [arn, arn + ':$SAVED', arn + ':$LATEST'] + ['%s:%s' % (arn, v) for v in versions]:
            try:
                conn.disassociate_security_profiles(InstanceId=c.s('InstanceId'), EntityType='AI_AGENT',
                                                    EntityArn=entity, SecurityProfiles=[{'Id': sp}])
            except ClientError as e:
                code, _ = code_and_msg(e)
                if is_not_found(e) or code in ('InvalidRequestException', 'InvalidParameterException',
                                               'ValidationException', 'ResourceConflictException'):
                    LOG.warning('disassociate %s skipped: %s', entity, e)
                    continue
                raise
    # Same as the prompt: no qualified ids on DeleteAIAgent; versions best effort, then the agent.
    for v in versions:
        _best_effort(lambda: qc.delete_ai_agent_version(assistantId=aid, aiAgentId=agent_id, versionNumber=int(v)),
                     'agent version %s' % v)
    tolerate_not_found(lambda: qc.delete_ai_agent(assistantId=aid, aiAgentId=agent_id), 'agent')


def agent_delete(c):
    _agent_delete(c, c.s('AssistantId'), c.old_pid())


# ------------------------------------------------------------------ LexBot
def lex_id_fn(c):
    return stable_id(c, ('InstanceId', 'BotName'), provisional_id(c))


def _lex_voice(c):
    return {'voiceId': c.o('VoiceId', 'Joanna'), 'engine': c.o('Engine', 'neural')}


def _lex_alias_arn(c, bot_id, alias_id):
    return c.arn('lex', 'bot-alias/%s/%s' % (bot_id, alias_id))


def _wait_bot(lex, bot_id):
    def probe():
        r = lex.describe_bot(botId=bot_id)
        return r.get('botStatus', ''), r
    wait_for('bot %s to be Available' % bot_id, probe, lambda s: s == 'Available',
             lambda s, r: s in ('Failed', 'Deleting'), 180)


def _lex_describe(fn):
    """Describe a Lex resource that was just created. Lex can answer ResourceNotFoundException for a few
    seconds after CreateBotVersion / CreateBotAlias (live, Dec 2026: DescribeBotVersion right after
    CreateBotVersion failed the stack), so not found means 'not ready yet' and the waiter keeps polling."""
    try:
        return fn()
    except ClientError as e:
        if is_not_found(e):
            return None
        raise


def _wait_locale(lex, bot_id, locale, want):
    def probe():
        r = _lex_describe(lambda: lex.describe_bot_locale(botId=bot_id, botVersion='DRAFT', localeId=locale))
        return (r or {}).get('botLocaleStatus', 'NotFoundYet'), r
    wait_for('bot locale %s to be %s' % (locale, '/'.join(want)), probe, lambda s: s in want,
             lambda s, r: s in ('Failed', 'Deleting'), 300)


def _build_locale(lex, bot_id, locale):
    lex.build_bot_locale(botId=bot_id, botVersion='DRAFT', localeId=locale)
    _wait_locale(lex, bot_id, locale, ('Built',))


def _publish_bot_version(lex, bot_id, locale):
    ver = lex.create_bot_version(botId=bot_id,
                                 botVersionLocaleSpecification={locale: {'sourceBotVersion': 'DRAFT'}})['botVersion']

    def probe():
        r = _lex_describe(lambda: lex.describe_bot_version(botId=bot_id, botVersion=ver))
        return (r or {}).get('botStatus', 'NotFoundYet'), r
    wait_for('bot version %s to be Available' % ver, probe, lambda s: s == 'Available',
             lambda s, r: s == 'Failed', 180)
    return ver


def _wait_alias(lex, bot_id, alias_id):
    def probe():
        r = _lex_describe(lambda: lex.describe_bot_alias(botId=bot_id, botAliasId=alias_id))
        return (r or {}).get('botAliasStatus', 'NotFoundYet'), r
    wait_for('bot alias %s to be Available' % alias_id, probe, lambda s: s == 'Available',
             lambda s, r: s == 'Failed', 180)


def _find_alias(lex, bot_id, name):
    aliases = pages(lex.list_bot_aliases, 'botAliasSummaries', token='nextToken', botId=bot_id)
    return next((a for a in aliases if a.get('botAliasName') == name), None)


def _associate_bot(c, conn, alias_arn):
    iid = c.s('InstanceId')
    have = [b.get('LexV2Bot', {}).get('AliasArn') for b in
            pages(conn.list_bots, 'LexBots', InstanceId=iid, LexVersion='V2')]
    if alias_arn in have:
        LOG.info('bot alias already associated with the instance')
        return
    conn.associate_bot(InstanceId=iid, LexV2Bot={'AliasArn': alias_arn})


def _intent_config(c):
    return {'qInConnectAssistantConfiguration': {'assistantArn': c.s('AssistantArn')}}


def _intent_args(c):
    """The AI agent intent in the shape the Connect console creates (CloudTrail, Dec 2026): name, description
    and a fulfillment step that plays the Q in Connect response and ends the turn. Live-verified on calls."""
    return {
        'intentName': LEX_INTENT_NAME,
        'description': 'This intent leverages Amazon Q in Connect to fulfill requests or tasks.',
        'parentIntentSignature': LEX_INTENT_SIGNATURE,
        'qInConnectIntentConfiguration': _intent_config(c),
        'fulfillmentCodeHook': {
            'enabled': False, 'active': True,
            'postFulfillmentStatusSpecification': {
                'successResponse': {'messageGroups': [
                    {'message': {'plainTextMessage': {'value': '((x-amz-lex:q-in-connect-response))'}}}]},
                'successNextStep': {'dialogAction': {'type': 'EndConversation'}}}}}


def _create_locale(lex, bot_id, locale, c):
    """Create the locale with the Amazon Connect agentic voice speech model (speechModelPreference Advanced,
    what the console sets for 'Speech model = Amazon Connect agentic voice', CloudTrail Dec 2026). The Lambda
    runtime SDK can predate that field, so an SDK that rejects it falls back to the default speech model."""
    args = dict(botId=bot_id, botVersion='DRAFT', localeId=locale, nluIntentConfidenceThreshold=0.4,
                voiceSettings=_lex_voice(c))
    try:
        lex.create_bot_locale(speechRecognitionSettings={'speechModelPreference': 'Advanced'}, **args)
    except ParamValidationError as e:
        LOG.warning('this SDK does not know speechRecognitionSettings, using the default speech model: %s', e)
        lex.create_bot_locale(**args)


LEX_BOT_DESCRIPTION = 'AI agent caller OTP verify sample'


def _lex_bot_tags():
    """The Connect admin website only opens a Conversational AI bot that carries AmazonConnectEnabled=True
    (live, Dec 2026: 403 'The Conversational AI bot does not have the required tag set' on a bot created by API)."""
    return dict(PROJECT_TAG, AmazonConnectEnabled='True')


def _lex_busy(code, msg):
    return code in ('ConflictException', 'PreconditionFailedException', 'ResourceInUseException')


def _lex_find_by_name(lex, name):
    bots = pages(lex.list_bots, 'botSummaries', token='nextToken',
                 filters=[{'name': 'BotName', 'values': [name], 'operator': 'EQ'}])
    return next((b for b in bots if b.get('botName') == name), None)


def _lex_remove(c, lex, conn, bot_id):
    """Disassociate the bot's aliases from the instance, delete the bot and wait until it is gone.
    Lex DeleteBot is asynchronous and refuses a bot that is still building or versioning, so busy errors
    are retried and this only returns once DescribeBot answers not found."""
    try:
        status = lex.describe_bot(botId=bot_id).get('botStatus', '')
    except ClientError as e:
        if is_not_found(e):
            return
        raise
    if status != 'Deleting':
        prefix = _lex_alias_arn(c, bot_id, '')
        iid = c.s('InstanceId')
        for b in pages(conn.list_bots, 'LexBots', InstanceId=iid, LexVersion='V2'):
            arn = (b.get('LexV2Bot') or {}).get('AliasArn') or ''
            if arn.startswith(prefix):
                tolerate_not_found(lambda: conn.disassociate_bot(InstanceId=iid, LexV2Bot={'AliasArn': arn}),
                                   'bot association')
        try:
            retry(lambda: lex.delete_bot(botId=bot_id, skipResourceInUseCheck=True), 18, 10, _lex_busy,
                  'delete_bot')
        except ClientError as e:
            if is_not_found(e):
                return
            raise
    wait_gone('bot %s' % bot_id, lambda: lex.describe_bot(botId=bot_id), 300)


def _lex_clear_leftover(c, lex, conn, name):
    """A bot with this name can survive an earlier failed deploy (live, Dec 2026: CreateBot answered
    PreconditionFailedException 'Bot with name ... already exists'). Remove it when this sample made it,
    otherwise stop with a clear message rather than touch someone else's bot."""
    found = _lex_find_by_name(lex, name)
    if not found:
        return
    bot_id = found['botId']
    try:
        desc = lex.describe_bot(botId=bot_id)
    except ClientError as e:
        if is_not_found(e):
            return
        raise
    if desc.get('botStatus') != 'Deleting' and desc.get('description') != LEX_BOT_DESCRIPTION:
        raise Fatal('A Lex bot named %s (%s) already exists in this account and was not created by this sample. '
                    'Delete it, or deploy with a DeploymentSuffix.' % (name, bot_id))
    LOG.warning('removing leftover bot %s (%s) from an earlier deploy', name, bot_id)
    _lex_remove(c, lex, conn, bot_id)


def lex_create(c):
    name, locale, alias_name = c.s('BotName'), c.o('Locale', 'en_US'), c.o('AliasName', 'live')
    lex, conn = client('lexv2-models'), client('connect')
    _lex_clear_leftover(c, lex, conn, name)

    def role_wait(code, msg):
        m = msg.lower()
        return code == 'ValidationException' and ('role' in m or 'assume' in m)
    resp = retry(lambda: lex.create_bot(
        botName=name, roleArn=c.s('RoleArn'), description=LEX_BOT_DESCRIPTION,
        dataPrivacy={'childDirected': False}, idleSessionTTLInSeconds=300, botTags=_lex_bot_tags()),
        10, 9, role_wait, 'create_bot')
    bot_id = resp['botId']
    # From here a failure reports the real bot ID, so the rollback Delete removes the bot and waits for it.
    state = getattr(c, 'state', None)
    if isinstance(state, dict):
        state['pid'] = bot_id
    _wait_bot(lex, bot_id)
    _create_locale(lex, bot_id, locale, c)
    _wait_locale(lex, bot_id, locale, ('NotBuilt', 'Built'))
    lex.create_intent(botId=bot_id, botVersion='DRAFT', localeId=locale, **_intent_args(c))
    _build_locale(lex, bot_id, locale)
    version = _publish_bot_version(lex, bot_id, locale)
    alias = lex.create_bot_alias(botAliasName=alias_name, botVersion=version, botId=bot_id,
                                 botAliasLocaleSettings={locale: {'enabled': True}})
    alias_id = alias['botAliasId']
    _wait_alias(lex, bot_id, alias_id)
    alias_arn = _lex_alias_arn(c, bot_id, alias_id)
    _associate_bot(c, conn, alias_arn)
    return {'PhysicalResourceId': bot_id, 'BotId': bot_id, 'BotVersion': version, 'AliasId': alias_id,
            'AliasArn': alias_arn}


def lex_update(c, old):
    bot_id, locale, alias_name = c.old_pid(), c.o('Locale', 'en_US'), c.o('AliasName', 'live')
    lex, conn = client('lexv2-models'), client('connect')
    alias = _find_alias(lex, bot_id, alias_name)
    if not alias:
        raise Fatal('Bot alias %s not found on bot %s' % (alias_name, bot_id))
    role_changed = old.get('RoleArn') != c.props.get('RoleArn')
    assistant_changed = old.get('AssistantArn') != c.props.get('AssistantArn')
    version = alias.get('botVersion', '')
    if role_changed or assistant_changed:
        def role_wait(code, msg):
            m = msg.lower()
            return code == 'ValidationException' and ('role' in m or 'assume' in m)
        if role_changed:
            retry(lambda: lex.update_bot(
                botId=bot_id, botName=c.s('BotName'), roleArn=c.s('RoleArn'),
                description=LEX_BOT_DESCRIPTION, dataPrivacy={'childDirected': False},
                idleSessionTTLInSeconds=300), 10, 9, role_wait, 'update_bot')
            _wait_bot(lex, bot_id)
        if assistant_changed:
            intents = pages(lex.list_intents, 'intentSummaries', token='nextToken', botId=bot_id,
                            botVersion='DRAFT', localeId=locale)
            # Match by signature: bots from earlier versions of this sample named the intent AIAgentIntent.
            intent = next((i for i in intents if i.get('parentIntentSignature') == LEX_INTENT_SIGNATURE
                           or i.get('intentName') in (LEX_INTENT_NAME, 'AIAgentIntent')), None)
            if not intent:
                raise Fatal('Intent %s not found on bot %s' % (LEX_INTENT_NAME, bot_id))
            lex.update_intent(intentId=intent['intentId'], botId=bot_id, botVersion='DRAFT', localeId=locale,
                              **_intent_args(c))
        _build_locale(lex, bot_id, locale)
        version = _publish_bot_version(lex, bot_id, locale)
        lex.update_bot_alias(botAliasId=alias['botAliasId'], botAliasName=alias_name, botVersion=version,
                             botId=bot_id, botAliasLocaleSettings={locale: {'enabled': True}})
        _wait_alias(lex, bot_id, alias['botAliasId'])
    # Bots from earlier versions of this sample lack the Connect tag; tagging is idempotent.
    lex.tag_resource(resourceARN=c.arn('lex', 'bot/%s' % bot_id), tags=_lex_bot_tags())
    alias_arn = _lex_alias_arn(c, bot_id, alias['botAliasId'])
    _associate_bot(c, conn, alias_arn)
    return {'BotId': bot_id, 'BotVersion': version, 'AliasId': alias['botAliasId'], 'AliasArn': alias_arn}


def lex_delete(c):
    _lex_remove(c, client('lexv2-models'), client('connect'), c.old_pid())


# ------------------------------------------------------------------ ContactFlow
def flow_id_fn(c):
    return stable_id(c, ('InstanceId', 'Name'), provisional_id(c))


def _flow_retry(fn, what):
    def should_retry(code, msg):
        return code == 'InvalidContactFlowException'
    try:
        return retry(fn, 5, 10, should_retry, what)
    except ClientError as e:
        code, msg = code_and_msg(e)
        if code == 'InvalidContactFlowException':
            problems = e.response.get('problems') or e.response.get('Problems') or []
            raise Fatal('InvalidContactFlowException: %s problems=%s' % (msg, json.dumps(problems)[:1500]))
        raise


def flow_create(c):
    iid, name = c.s('InstanceId'), c.s('Name')
    conn = client('connect')
    resp = _flow_retry(lambda: conn.create_contact_flow(
        InstanceId=iid, Name=name, Type=c.o('Type', 'CONTACT_FLOW'), Status='PUBLISHED', Content=c.s('Content'),
        Description=c.o('Description', name)[:500], Tags=dict(PROJECT_TAG)), 'create_contact_flow')
    fid = resp['ContactFlowId']
    return {'PhysicalResourceId': fid, 'FlowId': fid,
            'FlowArn': resp.get('ContactFlowArn') or '%s/contact-flow/%s' % (c.instance_arn(), fid)}


def flow_update(c, old):
    fid = c.old_pid()
    _flow_retry(lambda: client('connect').update_contact_flow_content(
        InstanceId=c.s('InstanceId'), ContactFlowId=fid, Content=c.s('Content')), 'update_contact_flow_content')
    return {'FlowId': fid, 'FlowArn': '%s/contact-flow/%s' % (c.instance_arn(), fid)}


def _flow_associations(conn, iid):
    return pages(conn.list_flow_associations, 'FlowAssociationSummaryList', InstanceId=iid,
                 ResourceType='VOICE_PHONE_NUMBER', MaxResults=100)


def flow_delete(c):
    iid, fid = c.s('InstanceId'), c.old_pid()
    conn = client('connect')
    try:
        assoc = _flow_associations(conn, iid)
    except ClientError as e:
        if not is_not_found(e):
            raise
        assoc = []
    for a in assoc:
        # FlowId in the result is a full flow ARN, never the bare id.
        if fid in (a.get('FlowId') or ''):
            phone = (a.get('ResourceId') or '').rsplit('/', 1)[-1]
            tolerate_not_found(lambda: conn.disassociate_phone_number_contact_flow(PhoneNumberId=phone,
                                                                                  InstanceId=iid), 'phone association')
    tolerate_not_found(lambda: conn.delete_contact_flow(InstanceId=iid, ContactFlowId=fid), 'flow')


# ------------------------------------------------------------------ PhoneNumberFlow
def phone_id_fn(c):
    if c.rtype == 'Update':
        held = c.old_pid()
        if held and c.old.get('PhoneNumberId') == c.props.get('PhoneNumberId'):
            return held
    phone, flow = c.s('PhoneNumberId'), c.s('FlowId')
    prev = 'none'
    for a in _flow_associations(client('connect'), c.s('InstanceId')):
        if phone in (a.get('ResourceId') or ''):
            cur = (a.get('FlowId') or '').rsplit('/', 1)[-1]
            if cur and cur != flow:
                prev = cur
            break
    return 'phone:%s:prev=%s' % (phone, prev)


def phone_create(c):
    client('connect').associate_phone_number_contact_flow(
        PhoneNumberId=c.s('PhoneNumberId'), InstanceId=c.s('InstanceId'), ContactFlowId=c.s('FlowId'))
    return {}


def phone_update(c, old):
    return phone_create(c)


def phone_delete(c):
    pid = c.old_pid()
    phone = c.s('PhoneNumberId')
    prev = pid.rsplit('prev=', 1)[-1] if 'prev=' in pid else 'none'
    iid = c.s('InstanceId')
    conn = client('connect')
    try:
        restore = prev != 'none'
        if restore:
            try:
                conn.describe_contact_flow(InstanceId=iid, ContactFlowId=prev)
            except ClientError as e:
                if not is_not_found(e):
                    raise
                restore = False
        if restore:
            conn.associate_phone_number_contact_flow(PhoneNumberId=phone, InstanceId=iid, ContactFlowId=prev)
        else:
            conn.disassociate_phone_number_contact_flow(PhoneNumberId=phone, InstanceId=iid)
    except ClientError as e:
        if not is_not_found(e):
            raise
        LOG.warning('phone number or flow already gone: %s', e)


# ------------------------------------------------------------------ action table
ACTIONS = {
    'Discover': (discover_id, discover_create, discover_update, lambda c: None),
    'EmptyBucket': (empty_bucket_id, lambda c: None, noop, empty_bucket_delete),
    'PutS3Object': (s3_object_id, s3_object_put, s3_object_update, s3_object_delete),
    'AppFlowIntegration': (appflow_id, appflow_create, appflow_update, appflow_delete),
    'SeedProfileWait': (seed_id, seed_wait, seed_update, lambda c: None),
    'Pipe': (pipe_id, pipe_create, pipe_update, pipe_delete),
    'EventIntegration': (ei_id, ei_create, ei_update, ei_delete),
    'BucketNotification': (notif_id, notif_create, notif_update, notif_delete),
    'LambdaAssociation': (lambda_assoc_id, lambda_assoc_create, lambda_assoc_update, lambda_assoc_delete),
    'FlowModuleTool': (module_id_fn, module_create, module_update, module_delete),
    'QConnectAssistant': (assistant_id_fn, assistant_create, assistant_update, assistant_delete),
    'AIPrompt': (prompt_id_fn, prompt_create, prompt_update, prompt_delete),
    'AIAgentSecurityProfile': (sp_id_fn, sp_create, sp_update, sp_delete),
    'AIAgent': (agent_id_fn, agent_create, agent_update, agent_delete),
    'LexBot': (lex_id_fn, lex_create, lex_update, lex_delete),
    'ContactFlow': (flow_id_fn, flow_create, flow_update, flow_delete),
    'PhoneNumberFlow': (phone_id_fn, phone_create, phone_update, phone_delete),
}


# ------------------------------------------------------------------ entry point
def _nothing_created(pid):
    return not pid or pid.startswith('new:') or pid.endswith('-invalid')


def _dispatch(event, context, state):
    c = Ctx(event, context)
    c.state = state
    rtype = c.rtype
    LOG.info('start %s %s %s id=%s', c.action, rtype, c.logical_id, event.get('PhysicalResourceId'))
    if rtype == 'Delete':
        pid = event.get('PhysicalResourceId')
        state['pid'] = pid
        if _nothing_created(pid):
            send(event, context, state, 'SUCCESS', 'nothing was created', pid)
            return
        if c.action not in ACTIONS:
            raise Fatal("Unknown Action '%s'" % c.action)
        try:
            ACTIONS[c.action][3](c)
        except ClientError as e:
            if not is_not_found(e):
                raise
            LOG.warning('delete: resource already gone: %s', e)
        send(event, context, state, 'SUCCESS', 'OK', pid)
        return
    if c.action not in ACTIONS:
        state['pid'] = event.get('PhysicalResourceId') or '%s-invalid' % c.logical_id
        raise Fatal("Unknown Action '%s'" % c.action)
    id_fn, create_fn, update_fn, _ = ACTIONS[c.action]
    try:
        pid = id_fn(c)
    except Exception:
        state['pid'] = event.get('PhysicalResourceId') or '%s-invalid' % c.logical_id
        raise
    state['pid'] = pid
    if rtype == 'Update' and pid == event.get('PhysicalResourceId'):
        data = update_fn(c, c.old) or {}
    else:
        data = create_fn(c) or {}
    # An action whose ID is only known after the call returns it in Data.
    pid = data.pop('PhysicalResourceId', None) or pid
    send(event, context, state, 'SUCCESS', 'OK', pid, data)


def _on_timeout(event, context, state, secs):
    props = event.get('ResourceProperties') or {}
    pid = state.get('pid') or event.get('PhysicalResourceId') or '%s-invalid' % event.get('LogicalResourceId', '')
    if event.get('RequestType') == 'Delete':
        pid = event.get('PhysicalResourceId')
    LOG.error('timer guard fired after %d s', secs)
    send(event, context, state, 'FAILED', 'timed out after %d s in %s' % (secs, props.get('Action', '')), pid)


def handler(event, context):
    state = {'sent': False, 'lock': threading.Lock(), 'pid': None}
    secs = max(0.1, context.get_remaining_time_in_millis() / 1000.0 - 30)
    timer = threading.Timer(secs, _on_timeout, args=(event, context, state, secs))
    timer.daemon = True
    timer.start()
    try:
        _dispatch(event, context, state)
    except BaseException as e:
        LOG.error('failure: %s\n%s', e, traceback.format_exc())
        action = (event.get('ResourceProperties') or {}).get('Action', '')
        if event.get('RequestType') == 'Delete':
            pid = event.get('PhysicalResourceId')
        else:
            pid = state.get('pid') or event.get('PhysicalResourceId') or '%s-invalid' % event.get('LogicalResourceId', '')
        send(event, context, state, 'FAILED', fail_reason(action, event.get('RequestType', ''), e), pid)
    finally:
        timer.cancel()
