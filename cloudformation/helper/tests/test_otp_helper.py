"""Unit tests for otp_helper. AWS is never called: every client is a stub."""
import json
import os
import sys
import threading
import unittest
from unittest import mock

from botocore.exceptions import ClientError

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import otp_helper as h  # noqa: E402

ACCT = '123456789012'
REGION = 'us-west-2'
IID = '11111111-2222-3333-4444-555555555555'
FOREIGN_ACCT = '9' * 12  # an account other than 123456789012
IARN = 'arn:aws:connect:%s:%s:instance/%s' % (REGION, ACCT, IID)
AID = 'asst-1'
ASSISTANT_ARN = 'arn:aws:wisdom:%s:%s:assistant/%s' % (REGION, ACCT, AID)
AGENT_ARN = 'arn:aws:wisdom:%s:%s:ai-agent/%s/agent-1' % (REGION, ACCT, AID)


def cerr(code, msg='boom', status=400, **extra):
    resp = {'Error': {'Code': code, 'Message': msg}, 'ResponseMetadata': {'HTTPStatusCode': status}}
    resp.update(extra)
    return ClientError(resp, 'Op')


def nf(msg='gone'):
    return cerr('ResourceNotFoundException', msg, 404)


class FakeContext(object):
    invoked_function_arn = 'arn:aws:lambda:%s:%s:function:x' % (REGION, ACCT)
    log_stream_name = 'stream'

    def __init__(self, ms=900000):
        self.ms = ms

    def get_remaining_time_in_millis(self):
        return self.ms


class Stub(object):
    """Records every call as (service, op, kwargs). Unconfigured operations return {}.
    A configured value may be a dict, an exception (raised), a callable, or a list of those
    (consumed in order, the last one repeats)."""

    def __init__(self, name, calls, resp=None, missing=()):
        self._name = name
        self._calls = calls
        self._resp = {k: (list(v) if isinstance(v, list) else v) for k, v in (resp or {}).items()}
        self._missing = set(missing)

    def __getattr__(self, op):
        if op.startswith('__') or op in self._missing:
            raise AttributeError(op)

        def fn(**kw):
            self._calls.append((self._name, op, kw))
            item = self._resp.get(op)
            if isinstance(item, list):
                item = item.pop(0) if len(item) > 1 else item[0]
            if callable(item):
                item = item(**kw)
            if isinstance(item, BaseException):
                raise item
            return {} if item is None else item
        return fn


class Base(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.svc = {}
        self.puts = []
        self.now = [1000000.0]

        def fake_sleep(s):
            self.now[0] += s

        def fake_time():
            return self.now[0]

        def fake_put(url, body):
            self.puts.append(json.loads(body.decode('utf-8')))
            return 200
        for p in (mock.patch('time.sleep', side_effect=fake_sleep), mock.patch('time.time', side_effect=fake_time),
                  mock.patch.object(h, '_http_put', side_effect=fake_put),
                  mock.patch.object(h, 'client', side_effect=self._client)):
            p.start()
            self.addCleanup(p.stop)

    def _client(self, service):
        if service not in self.svc:
            self.svc[service] = Stub(service, self.calls)
        return self.svc[service]

    def stub(self, service, resp=None, missing=()):
        self.svc[service] = Stub(service, self.calls, resp, missing)
        return self.svc[service]

    def run_event(self, action, rtype, props, old=None, pid=None, ms=900000):
        props = dict(props, Action=action, ServiceToken='arn:aws:lambda:%s:%s:function:x' % (REGION, ACCT))
        event = {'RequestType': rtype, 'ResponseURL': 'https://example.invalid/r', 'StackId': 'stack',
                 'RequestId': 'req', 'LogicalResourceId': 'Res', 'ResourceProperties': props}
        if old is not None:
            event['OldResourceProperties'] = dict(old, Action=action)
        if pid is not None:
            event['PhysicalResourceId'] = pid
        del self.puts[:]
        h.handler(event, FakeContext(ms))
        self.assertEqual(len(self.puts), 1, 'exactly one response expected, got %d' % len(self.puts))
        r = self.puts[0]
        return r['Status'], r['PhysicalResourceId'], r['Data'], r['Reason']

    def ok(self, *a, **kw):
        status, pid, data, reason = self.run_event(*a, **kw)
        self.assertEqual(status, 'SUCCESS', reason)
        return pid, data

    def bad(self, *a, **kw):
        status, pid, data, reason = self.run_event(*a, **kw)
        self.assertEqual(status, 'FAILED', 'expected FAILED, reason=%s' % reason)
        return pid, reason

    def ops(self, service=None):
        return [op for (s, op, kw) in self.calls if service is None or s == service]

    def call_args(self, op):
        return [kw for (s, o, kw) in self.calls if o == op]

    def index_of(self, op, nth=0):
        idx = [i for i, (s, o, kw) in enumerate(self.calls) if o == op]
        return idx[nth]


# ---------------------------------------------------------------- Discover
class DiscoverTests(Base):
    PROPS = {'ConnectInstance': IID, 'NotifyConfiguration': 'arn:aws:sms-voice:us-west-2:123456789012:'
             'notify-configuration/nc-abc', 'NotifyTemplateId': 't', 'WorkingQueueName': 'BasicQueue',
             'DeploymentSuffix': '', 'PhoneNumber': ''}

    def setUp(self):
        super().setUp()
        members = {}
        for s, o, m in h.CAPABILITIES:
            members.setdefault((s, o), []).append(m)
        p = mock.patch.object(h, '_operation_members', side_effect=lambda s, o: members[(s, o)])
        p.start()
        self.addCleanup(p.stop)
        self.members = members
        self.connect = {
            'describe_instance': {'Instance': {'InstanceStatus': 'ACTIVE'}},
            'list_queues': {'QueueSummaryList': [{'Id': 'q1', 'Name': 'BasicQueue', 'Arn': 'arn:q1'},
                                                 {'Id': 'q2', 'Name': 'Other', 'Arn': 'arn:q2'}]},
            'list_integration_associations': {'IntegrationAssociationSummaryList': []},
            'list_phone_numbers_v2': {'ListPhoneNumbersSummaryList': [
                {'PhoneNumberId': 'ph1', 'PhoneNumber': '+12065550100'}]},
            'list_contact_flow_modules': {'ContactFlowModulesSummaryList': []},
            'list_contact_flows': {'ContactFlowSummaryList': []},
            'list_security_profiles': {'SecurityProfileSummaryList': []},
        }
        self.stub('connect', self.connect)
        self.stub('customer-profiles', {'list_account_integrations': {'Items': [{'DomainName': 'dom'}]},
                                        'get_domain': {'DefaultEncryptionKey': 'arn:aws:kms:us-west-2:%s:key/k' % ACCT}})
        self.stub('dynamodb', {'describe_table': nf()})
        self.stub('pinpoint-sms-voice-v2', {'describe_notify_configurations': {
            'NotifyConfigurations': [{'Status': 'ACTIVE'}]}})

    def restub(self, **changes):
        self.connect.update(changes)
        self.stub('connect', self.connect)

    def test_create(self):
        pid, data = self.ok('Discover', 'Create', self.PROPS)
        self.assertEqual(pid, 'Discover:%s' % IID)
        self.assertEqual(data['ProfilesDomain'], 'dom')
        self.assertEqual(data['QueueId'], 'q1')
        self.assertEqual(data['QueueArn'], 'arn:q1')
        self.assertEqual(data['InstanceArn'], IARN)
        self.assertEqual(data['AssistantId'], '')
        self.assertEqual(data['NotifyConfigId'], 'nc-abc')
        self.assertTrue(data['DomainKmsKeyArn'].startswith('arn:aws:kms'))

    def test_create_accepts_instance_arn_and_existing_assistant_and_phone(self):
        self.restub(list_integration_associations={'IntegrationAssociationSummaryList': [
            {'IntegrationArn': ASSISTANT_ARN}]})
        props = dict(self.PROPS, ConnectInstance=IARN, PhoneNumber='+12065550100')
        pid, data = self.ok('Discover', 'Create', props)
        self.assertEqual(data['AssistantId'], AID)
        self.assertEqual(data['AssistantArn'], ASSISTANT_ARN)
        self.assertEqual(data['PhoneNumberId'], 'ph1')

    def test_update_same_props(self):
        pid, data = self.ok('Discover', 'Update', self.PROPS, old=self.PROPS, pid='Discover:%s' % IID)
        self.assertEqual(pid, 'Discover:%s' % IID)
        self.assertEqual(data['ProfilesDomain'], 'dom')

    def test_update_changed_queue_still_succeeds(self):
        props = dict(self.PROPS, WorkingQueueName='Other')
        pid, data = self.ok('Discover', 'Update', props, old=self.PROPS, pid='Discover:%s' % IID)
        self.assertEqual(data['QueueId'], 'q2')

    def test_update_other_instance_runs_create_path(self):
        other = '99999999-2222-3333-4444-555555555555'
        pid, data = self.ok('Discover', 'Update', dict(self.PROPS, ConnectInstance=other), old=self.PROPS,
                            pid='Discover:%s' % IID)
        self.assertEqual(pid, 'Discover:%s' % other)

    def test_delete_is_noop(self):
        self.ok('Discover', 'Delete', self.PROPS, pid='Discover:%s' % IID)
        self.assertEqual(self.calls, [])

    def test_foreign_region_arn_fails(self):
        arn = 'arn:aws:connect:us-east-1:%s:instance/%s' % (ACCT, IID)
        pid, reason = self.bad('Discover', 'Create', dict(self.PROPS, ConnectInstance=arn))
        self.assertIn('us-east-1', reason)
        self.assertIn('Region', reason)

    def test_foreign_account_arn_fails(self):
        arn = 'arn:aws:connect:%s:%s:instance/%s' % (REGION, FOREIGN_ACCT, IID)
        pid, reason = self.bad('Discover', 'Create', dict(self.PROPS, ConnectInstance=arn))
        self.assertIn(FOREIGN_ACCT, reason)

    def test_instance_not_active_fails(self):
        self.restub(describe_instance={'Instance': {'InstanceStatus': 'CREATION_IN_PROGRESS'}})
        pid, reason = self.bad('Discover', 'Create', self.PROPS)
        self.assertIn('not ACTIVE', reason)

    def test_no_domain_fails_with_message(self):
        self.stub('customer-profiles', {'list_account_integrations': {'Items': []}})
        pid, reason = self.bad('Discover', 'Create', self.PROPS)
        self.assertIn('Customer Profiles', reason)

    def test_missing_queue_lists_candidates(self):
        pid, reason = self.bad('Discover', 'Create', dict(self.PROPS, WorkingQueueName='Nope'))
        self.assertIn("'Nope'", reason)
        self.assertIn('BasicQueue', reason)
        self.assertIn('Other', reason)

    def test_missing_phone_lists_candidates(self):
        pid, reason = self.bad('Discover', 'Create', dict(self.PROPS, PhoneNumber='+12065550199'))
        self.assertIn('+12065550199', reason)
        self.assertIn('+12065550100', reason)

    def test_notify_not_active_fails(self):
        self.stub('pinpoint-sms-voice-v2', {'describe_notify_configurations': {
            'NotifyConfigurations': [{'Status': 'PENDING'}]}})
        pid, reason = self.bad('Discover', 'Create', self.PROPS)
        self.assertIn('not ACTIVE', reason)

    def test_notify_api_missing_is_skipped(self):
        self.stub('pinpoint-sms-voice-v2', missing=('describe_notify_configurations',))
        self.ok('Discover', 'Create', self.PROPS)

    def test_conflict_checked_on_create_only(self):
        for kind, patch in (('table', {'describe_table': {}}),):
            self.stub('dynamodb', patch)
            pid, reason = self.bad('Discover', 'Create', self.PROPS)
            self.assertIn('OTP_Store', reason)
            self.assertIn('DeploymentSuffix', reason)
            # the same state on Update is fine: the stack's own table legitimately exists
            self.ok('Discover', 'Update', self.PROPS, old=self.PROPS, pid='Discover:%s' % IID)

    def test_module_conflict_uses_suffix(self):
        self.restub(list_contact_flow_modules={'ContactFlowModulesSummaryList': [{'Name': 'VerifyCustomer-ab'}]})
        self.ok('Discover', 'Create', self.PROPS)  # blank suffix: no clash
        pid, reason = self.bad('Discover', 'Create', dict(self.PROPS, DeploymentSuffix='ab'))
        self.assertIn('VerifyCustomer-ab', reason)

    def test_flow_and_profile_conflicts(self):
        self.restub(list_contact_flows={'ContactFlowSummaryList': [{'Name': 'OTP-Verify-Inbound-Voice'}]})
        pid, reason = self.bad('Discover', 'Create', self.PROPS)
        self.assertIn('OTP-Verify-Inbound-Voice', reason)
        self.restub(list_contact_flows={'ContactFlowSummaryList': []},
                    list_security_profiles={'SecurityProfileSummaryList': [{'Name': 'otp-notify-ai-agent-otp'}]})
        pid, reason = self.bad('Discover', 'Create', self.PROPS)
        self.assertIn('otp-notify-ai-agent-otp', reason)

    def test_capability_guard_names_missing_member(self):
        self.members[('connect', 'CreateSecurityProfile')] = []
        pid, reason = self.bad('Discover', 'Create', self.PROPS)
        self.assertIn('AllowedFlowModules', reason)
        self.assertIn('boto3', reason)

    def test_capability_guard_real_runtime_has_all_members(self):
        # Uses the locally installed boto3 model data (no AWS call).
        import boto3
        real = boto3.client
        session_clients = {}

        def make(service):
            if service not in session_clients:
                session_clients[service] = real(service, region_name=REGION, aws_access_key_id='x',
                                                aws_secret_access_key='y')
            return session_clients[service]
        with mock.patch.object(h, 'client', side_effect=make), \
                mock.patch.object(h, '_operation_members', wraps=None) as m:
            m.side_effect = lambda s, o: list(make(s).meta.service_model.operation_model(o).input_shape.members)
            h.capability_guard()


# ---------------------------------------------------------------- EmptyBucket, PutS3Object
class S3Tests(Base):
    def test_empty_bucket_create_and_update_are_noops(self):
        pid, data = self.ok('EmptyBucket', 'Create', {'BucketName': 'b1'})
        self.assertEqual(pid, 'EmptyBucket:b1')
        self.ok('EmptyBucket', 'Update', {'BucketName': 'b1'}, old={'BucketName': 'b1'}, pid='EmptyBucket:b1')
        self.assertEqual(self.calls, [])

    def test_empty_bucket_update_new_bucket_runs_create_path(self):
        pid, data = self.ok('EmptyBucket', 'Update', {'BucketName': 'b2'}, old={'BucketName': 'b1'},
                            pid='EmptyBucket:b1')
        self.assertEqual(pid, 'EmptyBucket:b2')

    def test_empty_bucket_delete_pages_and_batches(self):
        versions = [
            {'Versions': [{'Key': 'k%d' % i, 'VersionId': 'v'} for i in range(1001)],
             'IsTruncated': True, 'NextKeyMarker': 'k1000', 'NextVersionIdMarker': 'v'},
            {'DeleteMarkers': [{'Key': 'm', 'VersionId': 'd'}], 'IsTruncated': False}]
        self.stub('s3', {'list_object_versions': versions, 'list_objects_v2': {'Contents': [{'Key': 'x'}]},
                         'delete_objects': {}})
        self.ok('EmptyBucket', 'Delete', {'BucketName': 'b1'}, pid='EmptyBucket:b1')
        batches = [len(kw['Delete']['Objects']) for kw in self.call_args('delete_objects')]
        self.assertEqual(batches, [1000, 2, 1])

    def test_empty_bucket_delete_errors_fail(self):
        self.stub('s3', {'list_object_versions': {'Versions': [{'Key': 'k', 'VersionId': 'v'}]},
                         'delete_objects': {'Errors': [{'Key': 'k', 'Code': 'AccessDenied'}]}})
        pid, reason = self.bad('EmptyBucket', 'Delete', {'BucketName': 'b1'}, pid='EmptyBucket:b1')
        self.assertIn('AccessDenied', reason)

    def test_empty_bucket_delete_bucket_not_found_is_done(self):
        self.stub('s3', {'list_object_versions': cerr('NoSuchBucket', 'no bucket', 404)})
        self.ok('EmptyBucket', 'Delete', {'BucketName': 'b1'}, pid='EmptyBucket:b1')

    def test_put_object_create_update_delete(self):
        props = {'BucketName': 'b1', 'Key': 'a.csv', 'Body': 'x,y\n1,2\n'}
        pid, data = self.ok('PutS3Object', 'Create', props)
        self.assertEqual(pid, 's3://b1/a.csv')
        self.assertEqual(self.call_args('put_object')[0]['Body'], b'x,y\n1,2\n')
        self.ok('PutS3Object', 'Update', dict(props, Body='z'), old=props, pid='s3://b1/a.csv')
        self.assertEqual(len(self.call_args('put_object')), 2)
        self.assertEqual(self.call_args('put_object')[1]['Body'], b'z')
        self.ok('PutS3Object', 'Delete', props, pid='s3://b1/a.csv')
        self.assertEqual(self.call_args('delete_object')[0]['Key'], 'a.csv')

    def test_put_object_new_key_runs_create_path(self):
        props = {'BucketName': 'b1', 'Key': 'b.csv', 'Body': 'q'}
        pid, data = self.ok('PutS3Object', 'Update', props, old=dict(props, Key='a.csv'), pid='s3://b1/a.csv')
        self.assertEqual(pid, 's3://b1/b.csv')

    def test_put_object_delete_not_found_is_done(self):
        self.stub('s3', {'delete_object': cerr('NoSuchKey', 'gone', 404)})
        self.ok('PutS3Object', 'Delete', {'BucketName': 'b1', 'Key': 'a.csv', 'Body': 'x'}, pid='s3://b1/a.csv')


# ---------------------------------------------------------------- AppFlowIntegration
class AppFlowTests(Base):
    URI = 'arn:aws:appflow:%s:%s:flow/f1' % (REGION, ACCT)
    PROPS = {'DomainName': 'dom', 'ObjectTypeName': 'otp_customer', 'FlowName': 'f1', 'BucketName': 'imp',
             'BucketPrefix': 'sample.csv', 'Columns': ['a', 'b', 'c'], 'StackKmsKeyArn': 'arn:stack-key',
             'DomainKmsKeyArn': ''}

    def stubs(self, items=None, flow=None, put=None):
        self.stub('customer-profiles', {'list_integrations': {'Items': items or []},
                                        'put_integration': put if put is not None else {'Uri': self.URI}})
        self.stub('appflow', {'describe_flow': flow if flow is not None else nf()})

    def test_create_new_builds_flow_definition(self):
        self.stubs()
        pid, data = self.ok('AppFlowIntegration', 'Create', self.PROPS)
        self.assertEqual(pid, self.URI)
        self.assertEqual(data['Uri'], self.URI)
        fd = self.call_args('put_integration')[0]['FlowDefinition']
        self.assertEqual(fd['KmsArn'], 'arn:stack-key')
        self.assertEqual(len(fd['Tasks']), 4)
        self.assertEqual(fd['Tasks'][0]['TaskType'], 'Filter')
        self.assertEqual(fd['Tasks'][0]['SourceFields'], ['a', 'b', 'c'])
        self.assertEqual(fd['SourceFlowConfig']['SourceConnectorProperties']['S3']['BucketPrefix'], 'sample.csv')
        self.assertEqual(fd['TriggerConfig']['TriggerProperties']['Scheduled']['DataPullMode'], 'Incremental')
        self.assertEqual(self.call_args('start_flow')[0]['flowName'], 'f1')

    def test_domain_key_wins_when_present(self):
        self.stubs()
        self.ok('AppFlowIntegration', 'Create', dict(self.PROPS, DomainKmsKeyArn='arn:domain-key'))
        self.assertEqual(self.call_args('put_integration')[0]['FlowDefinition']['KmsArn'], 'arn:domain-key')

    def test_orphan_integration_deleted_first(self):
        self.stubs(items=[{'Uri': self.URI}])
        self.ok('AppFlowIntegration', 'Create', self.PROPS)
        self.assertLess(self.index_of('delete_integration'), self.index_of('put_integration'))

    def test_existing_integration_and_flow_reused(self):
        self.stubs(items=[{'Uri': self.URI}], flow={'flowName': 'f1'})
        self.ok('AppFlowIntegration', 'Create', self.PROPS)
        self.assertEqual(self.call_args('put_integration'), [])
        self.assertEqual(self.call_args('delete_integration'), [])

    def test_put_integration_retries_on_bucket_errors(self):
        self.stubs(put=[cerr('AccessDeniedException', 'cannot read s3 bucket policy'),
                        cerr('BadRequestException', 'KMS GenerateDataKey denied'), {'Uri': self.URI}])
        self.ok('AppFlowIntegration', 'Create', self.PROPS)
        self.assertEqual(len(self.call_args('put_integration')), 3)

    def test_put_integration_other_error_fails_at_once(self):
        self.stubs(put=cerr('ValidationException', 'bad name'))
        pid, reason = self.bad('AppFlowIntegration', 'Create', self.PROPS)
        self.assertEqual(len(self.call_args('put_integration')), 1)
        self.assertIn('bad name', reason)

    def test_start_flow_failure_is_not_fatal(self):
        self.stubs()
        self.stub('appflow', {'describe_flow': nf(), 'start_flow': cerr('ConflictException', 'busy')})
        pid, data = self.ok('AppFlowIntegration', 'Create', self.PROPS)
        self.assertTrue(data['StartFlow'].startswith('warn:'))

    def test_update_unchanged_is_noop(self):
        self.stubs()
        pid, data = self.ok('AppFlowIntegration', 'Update', self.PROPS, old=self.PROPS, pid=self.URI)
        self.assertEqual(self.ops('customer-profiles'), [])

    def test_update_changed_recreates(self):
        self.stubs(items=[], flow=[{'flowName': 'f1'}, nf()])
        pid, data = self.ok('AppFlowIntegration', 'Update', dict(self.PROPS, BucketPrefix='other.csv'),
                            old=self.PROPS, pid=self.URI)
        self.assertEqual(pid, self.URI)
        self.assertLess(self.index_of('delete_flow'), self.index_of('put_integration'))
        fd = self.call_args('put_integration')[0]['FlowDefinition']
        self.assertEqual(fd['SourceFlowConfig']['SourceConnectorProperties']['S3']['BucketPrefix'], 'other.csv')

    def test_update_new_flow_name_runs_create_path(self):
        self.stubs()
        pid, data = self.ok('AppFlowIntegration', 'Update', dict(self.PROPS, FlowName='f2'), old=self.PROPS,
                            pid=self.URI)
        self.assertTrue(pid.endswith('flow/f2'))

    def test_delete(self):
        self.stubs(flow={'flowName': 'f1'})
        self.ok('AppFlowIntegration', 'Delete', self.PROPS, pid=self.URI)
        self.assertEqual(self.call_args('delete_integration')[0]['Uri'], self.URI)
        self.assertTrue(self.call_args('delete_flow')[0]['forceDelete'])

    def test_delete_not_found_is_done(self):
        self.stub('customer-profiles', {'delete_integration': nf()})
        self.stub('appflow', {'describe_flow': nf()})
        self.ok('AppFlowIntegration', 'Delete', self.PROPS, pid=self.URI)
        self.assertEqual(self.call_args('delete_flow'), [])


# ---------------------------------------------------------------- SeedProfileWait
class SeedTests(Base):
    PROPS = {'DomainName': 'dom', 'AccountNumber': '4482109', 'FlowName': 'f1'}
    PID = 'SeedWait:dom:%s' % ACCT

    def test_create_seen_after_polling(self):
        self.stub('customer-profiles', {'search_profiles': [{'Items': []}, {'Items': []}, {'Items': [{'x': 1}]}]})
        self.stub('appflow', {'describe_flow_execution_records': {'flowExecutions': []}})
        pid, data = self.ok('SeedProfileWait', 'Create', self.PROPS)
        self.assertEqual(pid, self.PID)
        self.assertEqual(data['Seeded'], 'yes')
        self.assertEqual(len(self.call_args('search_profiles')), 3)

    def test_create_timeout_is_success_with_seeded_no(self):
        self.stub('customer-profiles', {'search_profiles': {'Items': []}})
        pid, data = self.ok('SeedProfileWait', 'Create', self.PROPS)
        self.assertEqual(data['Seeded'], 'no')
        self.assertLessEqual(self.now[0] - 1000000.0, 800)

    def test_flow_run_error_fails(self):
        self.stub('customer-profiles', {'search_profiles': {'Items': []}})
        self.stub('appflow', {'describe_flow_execution_records': {'flowExecutions': [
            {'startedAt': '1', 'executionStatus': 'Successful'},
            {'startedAt': '2', 'executionStatus': 'Error',
             'executionResult': {'errorInfo': {'executionMessage': 'no access to bucket'}}}]}})
        pid, reason = self.bad('SeedProfileWait', 'Create', self.PROPS)
        self.assertIn('no access to bucket', reason)

    def test_update_same_props_polls_again(self):
        self.stub('customer-profiles', {'search_profiles': {'Items': [{'a': 1}]}})
        pid, data = self.ok('SeedProfileWait', 'Update', self.PROPS, old=self.PROPS, pid=self.PID)
        self.assertEqual(data['Seeded'], 'yes')

    def test_update_other_domain_runs_create_path(self):
        self.stub('customer-profiles', {'search_profiles': {'Items': [{'a': 1}]}})
        pid, data = self.ok('SeedProfileWait', 'Update', dict(self.PROPS, DomainName='d2'), old=self.PROPS,
                            pid=self.PID)
        self.assertEqual(pid, 'SeedWait:d2:%s' % ACCT)

    def test_delete_is_noop(self):
        self.ok('SeedProfileWait', 'Delete', self.PROPS, pid=self.PID)
        self.assertEqual(self.calls, [])


# ---------------------------------------------------------------- Pipe
class PipeTests(Base):
    PROPS = {'Name': 'pipe1', 'RoleArn': 'arn:aws:iam::%s:role/r' % ACCT, 'SourceArn': 'arn:stream',
             'TargetArn': 'arn:bus', 'InputTemplate': '{"data": <$.data>}', 'BatchSize': '1',
             'StartingPosition': 'LATEST'}

    def test_create_retries_role_propagation_and_waits_running(self):
        self.stub('pipes', {
            'describe_pipe': [nf(), {'CurrentState': 'CREATING'}, {'CurrentState': 'RUNNING'}],
            'create_pipe': [cerr('ValidationException', 'role cannot be assumed'),
                            cerr('ConflictException', 'Role not ready'), {}]})
        pid, data = self.ok('Pipe', 'Create', self.PROPS)
        self.assertEqual(pid, 'pipe1')
        self.assertEqual(len(self.call_args('create_pipe')), 3)
        kw = self.call_args('create_pipe')[0]
        self.assertEqual(kw['SourceParameters']['KinesisStreamParameters'], {'StartingPosition': 'LATEST',
                                                                          'BatchSize': 1})
        self.assertEqual(kw['TargetParameters']['InputTemplate'], '{"data": <$.data>}')

    def test_create_other_error_fails(self):
        self.stub('pipes', {'describe_pipe': nf(), 'create_pipe': cerr('ValidationException', 'bad source')})
        self.bad('Pipe', 'Create', self.PROPS)
        self.assertEqual(len(self.call_args('create_pipe')), 1)

    def test_create_failed_state_fails_with_reason(self):
        self.stub('pipes', {'describe_pipe': [nf(), {'CurrentState': 'CREATE_FAILED', 'StateReason': 'no access'}]})
        pid, reason = self.bad('Pipe', 'Create', self.PROPS)
        self.assertIn('no access', reason)

    def test_create_existing_is_reused(self):
        self.stub('pipes', {'describe_pipe': {'CurrentState': 'RUNNING'}})
        self.ok('Pipe', 'Create', self.PROPS)
        self.assertEqual(self.call_args('create_pipe'), [])

    def test_update_same_name(self):
        self.stub('pipes', {'describe_pipe': {'CurrentState': 'RUNNING'},
                            'update_pipe': [cerr('ValidationException', 'role not assumable'), {}]})
        pid, data = self.ok('Pipe', 'Update', dict(self.PROPS, BatchSize='2'), old=self.PROPS, pid='pipe1')
        self.assertEqual(pid, 'pipe1')
        self.assertEqual(len(self.call_args('update_pipe')), 2)
        self.assertEqual(self.call_args('update_pipe')[-1]['SourceParameters']['KinesisStreamParameters']['BatchSize'], 2)

    def test_update_new_name_runs_create_path(self):
        self.stub('pipes', {'describe_pipe': [nf(), {'CurrentState': 'RUNNING'}]})
        pid, data = self.ok('Pipe', 'Update', dict(self.PROPS, Name='pipe2'), old=self.PROPS, pid='pipe1')
        self.assertEqual(pid, 'pipe2')
        self.assertEqual(len(self.call_args('create_pipe')), 1)

    def test_delete_waits_until_gone(self):
        self.stub('pipes', {'describe_pipe': [{'CurrentState': 'DELETING'}, nf()]})
        self.ok('Pipe', 'Delete', self.PROPS, pid='pipe1')
        self.assertEqual(len(self.call_args('delete_pipe')), 1)
        self.assertEqual(len(self.call_args('describe_pipe')), 2)

    def test_delete_not_found_is_done(self):
        self.stub('pipes', {'delete_pipe': nf()})
        self.ok('Pipe', 'Delete', self.PROPS, pid='pipe1')


# ---------------------------------------------------------------- EventIntegration
class EventIntegrationTests(Base):
    PROPS = {'Name': 'ei1', 'EventFilterSource': 'Pipe pipe1', 'EventBridgeBus': 'bus1', 'Description': 'd'}

    def test_create_new(self):
        self.stub('appintegrations', {'get_event_integration': nf(),
                                      'create_event_integration': {'EventIntegrationArn': 'arn:ei1'}})
        pid, data = self.ok('EventIntegration', 'Create', self.PROPS)
        self.assertEqual(pid, 'ei1')
        self.assertEqual(data['Arn'], 'arn:ei1')
        kw = self.call_args('create_event_integration')[0]
        self.assertEqual(kw['EventFilter'], {'Source': 'Pipe pipe1'})
        self.assertEqual(kw['EventBridgeBus'], 'bus1')

    def test_create_reuses_existing(self):
        self.stub('appintegrations', {'get_event_integration': {'EventIntegrationArn': 'arn:ei1'}})
        pid, data = self.ok('EventIntegration', 'Create', self.PROPS)
        self.assertEqual(data['Arn'], 'arn:ei1')
        self.assertEqual(self.call_args('create_event_integration'), [])

    def test_update_same_name_returns_arn(self):
        self.stub('appintegrations', {'get_event_integration': {'EventIntegrationArn': 'arn:ei1'}})
        pid, data = self.ok('EventIntegration', 'Update', self.PROPS, old=self.PROPS, pid='ei1')
        self.assertEqual(data['Arn'], 'arn:ei1')

    def test_update_new_name_runs_create_path(self):
        self.stub('appintegrations', {'get_event_integration': nf(),
                                      'create_event_integration': {'EventIntegrationArn': 'arn:ei2'}})
        pid, data = self.ok('EventIntegration', 'Update', dict(self.PROPS, Name='ei2'), old=self.PROPS, pid='ei1')
        self.assertEqual(pid, 'ei2')

    def test_delete_waits_for_associations_and_rules(self):
        self.stub('appintegrations', {'delete_event_integration': [
            cerr('InvalidRequestException', 'has EventIntegrationAssociations'), {}]})
        self.stub('events', {'list_rules': [{'Rules': [{'Name': 'r1'}]}, {'Rules': []}]})
        self.ok('EventIntegration', 'Delete', self.PROPS, pid='ei1')
        self.assertEqual(len(self.call_args('delete_event_integration')), 2)
        self.assertEqual(len(self.call_args('list_rules')), 2)

    def test_delete_fails_when_rules_remain(self):
        self.stub('events', {'list_rules': {'Rules': [{'Name': 'stuck-rule'}]}})
        pid, reason = self.bad('EventIntegration', 'Delete', self.PROPS, pid='ei1')
        self.assertIn('stuck-rule', reason)

    def test_delete_not_found_is_done(self):
        self.stub('appintegrations', {'delete_event_integration': nf()})
        self.stub('events', {'list_rules': nf()})
        self.ok('EventIntegration', 'Delete', self.PROPS, pid='ei1')


# ---------------------------------------------------------------- BucketNotification
class NotificationTests(Base):
    PROPS = {'BucketName': 'drop', 'LambdaArn': 'arn:aws:lambda:us-west-2:123456789012:function:d',
             'Events': ['s3:ObjectCreated:*'], 'Suffix': '.csv'}

    def test_create_retries_until_trigger_validates(self):
        self.stub('s3', {'put_bucket_notification_configuration': [
            cerr('InvalidArgument', 'Unable to validate the following destination'), {}]})
        pid, data = self.ok('BucketNotification', 'Create', self.PROPS)
        self.assertEqual(pid, 'Notification:drop')
        calls = self.call_args('put_bucket_notification_configuration')
        self.assertEqual(len(calls), 2)
        entry = calls[0]['NotificationConfiguration']['LambdaFunctionConfigurations'][0]
        self.assertEqual(entry['Events'], ['s3:ObjectCreated:*'])
        self.assertEqual(entry['Filter']['Key']['FilterRules'], [{'Name': 'suffix', 'Value': '.csv'}])

    def test_create_other_error_fails(self):
        self.stub('s3', {'put_bucket_notification_configuration': cerr('AccessDenied', 'no')})
        self.bad('BucketNotification', 'Create', self.PROPS)
        self.assertEqual(len(self.call_args('put_bucket_notification_configuration')), 1)

    def test_update_same_bucket_puts_again(self):
        self.ok('BucketNotification', 'Update', dict(self.PROPS, Suffix='.txt'), old=self.PROPS,
                pid='Notification:drop')
        self.assertEqual(len(self.call_args('put_bucket_notification_configuration')), 1)

    def test_update_other_bucket_runs_create_path(self):
        pid, data = self.ok('BucketNotification', 'Update', dict(self.PROPS, BucketName='d2'), old=self.PROPS,
                            pid='Notification:drop')
        self.assertEqual(pid, 'Notification:d2')

    def test_delete_puts_empty_config(self):
        self.ok('BucketNotification', 'Delete', self.PROPS, pid='Notification:drop')
        self.assertEqual(self.call_args('put_bucket_notification_configuration')[0]['NotificationConfiguration'], {})

    def test_delete_bucket_gone_is_done(self):
        self.stub('s3', {'put_bucket_notification_configuration': cerr('NoSuchBucket', 'gone', 404)})
        self.ok('BucketNotification', 'Delete', self.PROPS, pid='Notification:drop')


# ---------------------------------------------------------------- LambdaAssociation
class LambdaAssociationTests(Base):
    A1 = 'arn:aws:lambda:us-west-2:123456789012:function:gen'
    A2 = 'arn:aws:lambda:us-west-2:123456789012:function:val'
    A3 = 'arn:aws:lambda:us-west-2:123456789012:function:other'

    def test_create_associates_only_missing(self):
        self.stub('connect', {'list_lambda_functions': {'LambdaFunctions': [self.A1]}})
        pid, data = self.ok('LambdaAssociation', 'Create', {'InstanceId': IID, 'FunctionArns': [self.A1, self.A2]})
        self.assertEqual(pid, 'LambdaAssoc:%s' % IID)
        self.assertEqual([kw['FunctionArn'] for kw in self.call_args('associate_lambda_function')], [self.A2])

    def test_update_adds_and_removes(self):
        self.stub('connect', {'list_lambda_functions': {'LambdaFunctions': [self.A1, self.A2]}})
        self.ok('LambdaAssociation', 'Update', {'InstanceId': IID, 'FunctionArns': [self.A2, self.A3]},
                old={'InstanceId': IID, 'FunctionArns': [self.A1, self.A2]}, pid='LambdaAssoc:%s' % IID)
        self.assertEqual([kw['FunctionArn'] for kw in self.call_args('associate_lambda_function')], [self.A3])
        self.assertEqual([kw['FunctionArn'] for kw in self.call_args('disassociate_lambda_function')], [self.A1])

    def test_update_other_instance_runs_create_path(self):
        other = 'aaaaaaaa-2222-3333-4444-555555555555'
        self.stub('connect', {'list_lambda_functions': {'LambdaFunctions': []}})
        pid, data = self.ok('LambdaAssociation', 'Update', {'InstanceId': other, 'FunctionArns': [self.A1]},
                            old={'InstanceId': IID, 'FunctionArns': [self.A1]}, pid='LambdaAssoc:%s' % IID)
        self.assertEqual(pid, 'LambdaAssoc:%s' % other)

    def test_delete_disassociates_each_and_tolerates_not_found(self):
        self.stub('connect', {'disassociate_lambda_function': [nf(), {}]})
        self.ok('LambdaAssociation', 'Delete', {'InstanceId': IID, 'FunctionArns': [self.A1, self.A2]},
                pid='LambdaAssoc:%s' % IID)
        self.assertEqual(len(self.call_args('disassociate_lambda_function')), 2)


# ---------------------------------------------------------------- FlowModuleTool
def module_content():
    return json.dumps({
        'Version': '2019-10-30',
        'Metadata': {'name': 'VerifyCustomer', 'description': 'Verify the caller',
                     'settings': {'input': {'schema': {'type': 'object', 'properties': {'accountNumber': {
                         'type': 'string'}}, 'required': ['accountNumber']}},
                         'resultData': {'schema': {'type': 'object', 'properties': {'verificationStatus': {
                             'type': 'string'}}}}}},
        'Actions': []})


class ModuleTests(Base):
    PROPS = {'InstanceId': IID, 'Name': 'VerifyCustomer', 'Content': module_content()}

    def stubs(self, enabled=True, aliases=None, delete=None):
        self.stub('connect', {
            'create_contact_flow_module': {'Id': 'm1', 'Arn': 'arn:m1'},
            'describe_contact_flow_module': {'ContactFlowModule': {
                'Id': 'm1', 'Arn': 'arn:m1', 'ExternalInvocationConfiguration': {'Enabled': enabled}}},
            'create_contact_flow_module_version': {'Version': 2},
            'list_contact_flow_module_aliases': {'ContactFlowModuleAliasSummaryList': aliases or []},
            'create_contact_flow_module_alias': {'AliasId': 'a1'},
            'delete_contact_flow_module': delete if delete is not None else {}})

    def test_create_order_and_data(self):
        self.stubs()
        pid, data = self.ok('FlowModuleTool', 'Create', self.PROPS)
        self.assertEqual(pid, 'm1')
        self.assertEqual(data, {'ModuleId': 'm1', 'ModuleArn': 'arn:m1', 'Version': '2', 'AliasId': 'a1'})
        order = [o for o in self.ops('connect') if o in (
            'create_contact_flow_module', 'describe_contact_flow_module', 'create_contact_flow_module_version',
            'create_contact_flow_module_alias')]
        self.assertEqual(order, ['create_contact_flow_module', 'describe_contact_flow_module',
                                 'create_contact_flow_module_version', 'create_contact_flow_module_alias'])
        kw = self.call_args('create_contact_flow_module')[0]
        self.assertEqual(kw['ExternalInvocationConfiguration'], {'Enabled': True})
        self.assertEqual(kw['Tags'], {'project': 'otp-verify-sample'})
        settings = json.loads(kw['Settings'])
        self.assertIn('input', settings)
        self.assertEqual(kw['Description'], 'Verify the caller')
        alias = self.call_args('create_contact_flow_module_alias')[0]
        self.assertEqual(alias['AliasName'], 'live')
        self.assertEqual(alias['ContactFlowModuleVersion'], 2)

    def test_create_external_invocation_off_fails_and_cleans_up(self):
        self.stubs(enabled=False)
        pid, reason = self.bad('FlowModuleTool', 'Create', self.PROPS)
        self.assertIn('External invocation', reason)
        self.assertEqual(len(self.call_args('delete_contact_flow_module')), 1)

    def test_create_content_without_settings_fails(self):
        self.stubs()
        pid, reason = self.bad('FlowModuleTool', 'Create', dict(self.PROPS, Content='{"Metadata": {}}'))
        self.assertIn('Metadata.settings', reason)
        self.assertEqual(self.call_args('create_contact_flow_module'), [])

    def test_update_moves_alias(self):
        self.stubs(aliases=[{'AliasName': 'live', 'AliasId': 'a1'}])
        pid, data = self.ok('FlowModuleTool', 'Update', dict(self.PROPS, Content=module_content() + ' '),
                            old=self.PROPS, pid='m1')
        self.assertEqual(pid, 'm1')
        self.assertEqual(data['Version'], '2')
        self.assertEqual(data['AliasId'], 'a1')
        self.assertEqual(len(self.call_args('update_contact_flow_module_content')), 1)
        self.assertEqual(self.call_args('update_contact_flow_module_alias')[0]['AliasId'], 'a1')
        self.assertEqual(self.call_args('create_contact_flow_module_alias'), [])
        self.assertEqual(self.call_args('create_contact_flow_module'), [])

    def test_update_new_name_runs_create_path(self):
        self.stubs()
        pid, data = self.ok('FlowModuleTool', 'Update', dict(self.PROPS, Name='VerifyCustomer-ab'),
                            old=self.PROPS, pid='m0')
        self.assertEqual(pid, 'm1')
        self.assertEqual(len(self.call_args('create_contact_flow_module')), 1)

    def test_delete_removes_aliases_first(self):
        self.stubs(aliases=[{'AliasName': 'live', 'AliasId': 'a1'}, {'AliasName': 'x', 'AliasId': 'a2'}])
        self.ok('FlowModuleTool', 'Delete', self.PROPS, pid='m1')
        self.assertEqual(len(self.call_args('delete_contact_flow_module_alias')), 2)
        self.assertLess(self.index_of('delete_contact_flow_module_alias', 1), self.index_of('delete_contact_flow_module'))

    def test_delete_retries_while_in_use(self):
        self.stubs(delete=[cerr('ResourceInUseException', 'in use by agent'), {}])
        self.ok('FlowModuleTool', 'Delete', self.PROPS, pid='m1')
        self.assertEqual(len(self.call_args('delete_contact_flow_module')), 2)

    def test_delete_not_found_is_done(self):
        self.stubs(delete=nf())
        self.ok('FlowModuleTool', 'Delete', self.PROPS, pid='m1')

    def test_delete_provisional_id_means_nothing_created(self):
        self.ok('FlowModuleTool', 'Delete', self.PROPS, pid='new:FlowModuleTool:Res')
        self.assertEqual(self.calls, [])


# ---------------------------------------------------------------- QConnectAssistant
class AssistantTests(Base):
    PROPS = {'InstanceId': IID, 'AssistantId': '', 'AssistantName': 'otp-notify-assistant'}

    def test_create_reuses_discovered_assistant_without_writes(self):
        pid, data = self.ok('QConnectAssistant', 'Create', dict(self.PROPS, AssistantId=AID))
        self.assertEqual(pid, 'assistant:reused:%s' % AID)
        self.assertEqual(data['AssistantArn'], ASSISTANT_ARN)
        self.assertEqual(data['Created'], 'no')
        self.assertEqual(self.calls, [])

    def test_create_new_links_to_instance(self):
        self.stub('qconnect', {'create_assistant': {'assistant': {'assistantId': 'a9', 'assistantArn': 'arn:a9'}}})
        pid, data = self.ok('QConnectAssistant', 'Create', self.PROPS)
        self.assertEqual(pid, 'assistant:created:a9')
        self.assertEqual(data['Created'], 'yes')
        self.assertEqual(self.call_args('create_assistant')[0]['type'], 'AGENT')
        link = self.call_args('create_integration_association')[0]
        self.assertEqual(link['IntegrationType'], 'WISDOM_ASSISTANT')
        self.assertEqual(link['IntegrationArn'], 'arn:a9')

    def test_create_link_failure_removes_assistant(self):
        self.stub('qconnect', {'create_assistant': {'assistant': {'assistantId': 'a9', 'assistantArn': 'arn:a9'}}})
        self.stub('connect', {'create_integration_association': cerr('AccessDeniedException', 'no')})
        self.bad('QConnectAssistant', 'Create', self.PROPS)
        self.assertEqual(self.call_args('delete_assistant')[0]['assistantId'], 'a9')

    def test_update_same_props_is_noop(self):
        pid, data = self.ok('QConnectAssistant', 'Update', self.PROPS, old=self.PROPS, pid='assistant:created:a9')
        self.assertEqual(pid, 'assistant:created:a9')
        self.assertEqual(data['AssistantId'], 'a9')
        self.assertEqual(self.calls, [])

    def test_update_keeps_ownership_when_discover_now_sees_our_assistant(self):
        pid, data = self.ok('QConnectAssistant', 'Update', dict(self.PROPS, AssistantId='a9'), old=self.PROPS,
                            pid='assistant:created:a9')
        self.assertEqual(pid, 'assistant:created:a9')
        self.assertEqual(self.calls, [])

    def test_update_to_a_different_assistant_runs_create_path(self):
        pid, data = self.ok('QConnectAssistant', 'Update', dict(self.PROPS, AssistantId='other'), old=self.PROPS,
                            pid='assistant:created:a9')
        self.assertEqual(pid, 'assistant:reused:other')

    def test_delete_created_unlinks_then_deletes(self):
        self.stub('connect', {'list_integration_associations': {'IntegrationAssociationSummaryList': [
            {'IntegrationArn': 'arn:aws:wisdom:%s:%s:assistant/a9' % (REGION, ACCT), 'IntegrationAssociationId': 'ia1'},
            {'IntegrationArn': ASSISTANT_ARN, 'IntegrationAssociationId': 'ia2'}]}})
        self.ok('QConnectAssistant', 'Delete', self.PROPS, pid='assistant:created:a9')
        self.assertEqual([kw['IntegrationAssociationId'] for kw in self.call_args('delete_integration_association')],
                         ['ia1'])
        self.assertLess(self.index_of('delete_integration_association'), self.index_of('delete_assistant'))

    def test_delete_reused_does_nothing(self):
        self.ok('QConnectAssistant', 'Delete', self.PROPS, pid='assistant:reused:%s' % AID)
        self.assertEqual(self.calls, [])

    def test_delete_created_not_found_is_done(self):
        self.stub('qconnect', {'delete_assistant': nf()})
        self.stub('connect', {'list_integration_associations': nf()})
        self.ok('QConnectAssistant', 'Delete', self.PROPS, pid='assistant:created:a9')


# ---------------------------------------------------------------- AIPrompt
class PromptTests(Base):
    PROPS = {'AssistantId': AID, 'Name': 'otp-notify-otp-verify-prompt', 'Text': 'You are an agent.'}

    def test_create_new(self):
        self.stub('qconnect', {'list_ai_prompts': {'aiPromptSummaries': []},
                               'create_ai_prompt': {'aiPrompt': {'aiPromptId': 'p1'}},
                               'create_ai_prompt_version': {'versionNumber': 1}})
        pid, data = self.ok('AIPrompt', 'Create', self.PROPS)
        self.assertEqual(pid, 'p1')
        self.assertEqual(data, {'PromptId': 'p1', 'PromptVersion': '1', 'PromptRef': 'p1:1'})
        kw = self.call_args('create_ai_prompt')[0]
        self.assertEqual((kw['type'], kw['templateType'], kw['apiFormat'], kw['visibilityStatus']),
                         ('ORCHESTRATION', 'TEXT', 'MESSAGES', 'PUBLISHED'))
        self.assertEqual(kw['modelId'], h.DEFAULT_MODEL_ID)
        self.assertEqual(kw['templateConfiguration'],
                         {'textFullAIPromptEditTemplateConfiguration': {'text': 'You are an agent.'}})

    def test_create_existing_by_name_updates(self):
        self.stub('qconnect', {'list_ai_prompts': {'aiPromptSummaries': [
            {'name': self.PROPS['Name'], 'aiPromptId': 'p7'}]},
            'create_ai_prompt_version': {'aiPrompt': {'versionNumber': 6}}})
        pid, data = self.ok('AIPrompt', 'Create', self.PROPS)
        self.assertEqual(pid, 'p7')
        self.assertEqual(data['PromptRef'], 'p7:6')
        self.assertEqual(self.call_args('create_ai_prompt'), [])
        self.assertEqual(len(self.call_args('update_ai_prompt')), 1)

    def test_update_new_version(self):
        self.stub('qconnect', {'create_ai_prompt_version': {'versionNumber': 2}})
        pid, data = self.ok('AIPrompt', 'Update', dict(self.PROPS, Text='new text'), old=self.PROPS, pid='p1')
        self.assertEqual(pid, 'p1')
        self.assertEqual(data['PromptRef'], 'p1:2')
        self.assertEqual(self.call_args('update_ai_prompt')[0]['templateConfiguration'][
            'textFullAIPromptEditTemplateConfiguration']['text'], 'new text')

    def test_update_new_name_runs_create_path(self):
        self.stub('qconnect', {'list_ai_prompts': {'aiPromptSummaries': []},
                               'create_ai_prompt': {'aiPrompt': {'aiPromptId': 'p2'}},
                               'create_ai_prompt_version': {'versionNumber': 1}})
        pid, data = self.ok('AIPrompt', 'Update', dict(self.PROPS, Name='other'), old=self.PROPS, pid='p1')
        self.assertEqual(pid, 'p2')

    def test_delete_versions_then_prompt(self):
        self.stub('qconnect', {'list_ai_prompt_versions': {'aiPromptVersionSummaries': [
            {'versionNumber': 1}, {'aiPrompt': {'versionNumber': 2}}]}})
        self.ok('AIPrompt', 'Delete', self.PROPS, pid='p1')
        # Versions go through DeleteAIPromptVersion (DeleteAIPrompt rejects a qualified id), then the prompt.
        self.assertEqual([(kw['aiPromptId'], kw['versionNumber']) for kw in self.call_args('delete_ai_prompt_version')],
                         [('p1', 1), ('p1', 2)])
        self.assertEqual([kw['aiPromptId'] for kw in self.call_args('delete_ai_prompt')], ['p1'])

    def test_delete_not_found_is_done(self):
        self.stub('qconnect', {'list_ai_prompt_versions': nf()})
        self.ok('AIPrompt', 'Delete', self.PROPS, pid='p1')


# ---------------------------------------------------------------- AIAgentSecurityProfile
class SecurityProfileTests(Base):
    PROPS = {'InstanceId': IID, 'Name': 'otp-notify-ai-agent-otp', 'FlowModuleIds': ['m1', 'm2', 'm3']}

    def test_create_permissions_and_modules(self):
        self.stub('connect', {'list_security_profiles': {'SecurityProfileSummaryList': []},
                              'create_security_profile': {'SecurityProfileId': 'sp1'}})
        pid, data = self.ok('AIAgentSecurityProfile', 'Create', self.PROPS)
        self.assertEqual(pid, 'sp1')
        self.assertEqual(data['SecurityProfileId'], 'sp1')
        kw = self.call_args('create_security_profile')[0]
        self.assertIn('ContactFlowModules.Execute', kw['Permissions'])
        self.assertIn('BasicAgentAccess', kw['Permissions'])
        self.assertEqual(kw['AllowedFlowModules'], [{'FlowModuleId': m, 'Type': 'MCP'} for m in ('m1', 'm2', 'm3')])

    def test_create_existing_by_name_updates(self):
        self.stub('connect', {'list_security_profiles': {'SecurityProfileSummaryList': [
            {'Name': self.PROPS['Name'], 'Id': 'sp9'}]}})
        pid, data = self.ok('AIAgentSecurityProfile', 'Create', self.PROPS)
        self.assertEqual(pid, 'sp9')
        self.assertEqual(self.call_args('create_security_profile'), [])
        self.assertIn('ContactFlowModules.Execute', self.call_args('update_security_profile')[0]['Permissions'])

    def test_update_same_name(self):
        pid, data = self.ok('AIAgentSecurityProfile', 'Update', dict(self.PROPS, FlowModuleIds=['m1', 'm4']),
                            old=self.PROPS, pid='sp1')
        self.assertEqual(pid, 'sp1')
        kw = self.call_args('update_security_profile')[0]
        self.assertEqual([m['FlowModuleId'] for m in kw['AllowedFlowModules']], ['m1', 'm4'])
        self.assertEqual({m['Type'] for m in kw['AllowedFlowModules']}, {'MCP'})

    def test_update_new_name_runs_create_path(self):
        self.stub('connect', {'list_security_profiles': {'SecurityProfileSummaryList': []},
                              'create_security_profile': {'SecurityProfileId': 'sp2'}})
        pid, data = self.ok('AIAgentSecurityProfile', 'Update', dict(self.PROPS, Name='n2'), old=self.PROPS,
                            pid='sp1')
        self.assertEqual(pid, 'sp2')

    def test_delete_retries_in_use(self):
        self.stub('connect', {'delete_security_profile': [cerr('ResourceInUseException', 'in use'), {}]})
        self.ok('AIAgentSecurityProfile', 'Delete', self.PROPS, pid='sp1')
        self.assertEqual(len(self.call_args('delete_security_profile')), 2)

    def test_delete_not_found_is_done(self):
        self.stub('connect', {'delete_security_profile': nf()})
        self.ok('AIAgentSecurityProfile', 'Delete', self.PROPS, pid='sp1')


# ---------------------------------------------------------------- AIAgent
def settings_doc(desc):
    return {'Metadata': {'description': desc, 'settings': {
        'input': {'schema': {'type': 'object', 'properties': {'in': {'type': 'string'}}}},
        'resultData': {'schema': {'type': 'object', 'properties': {'out': {'type': 'string'}}}}}}}


class AgentTests(Base):
    PROPS = {'InstanceId': IID, 'AssistantId': AID, 'Name': 'otp-notify-otp-verify-agent', 'PromptRef': 'p1:3',
             'SecurityProfileId': 'sp1',
             'ModuleTools': [{'ToolName': 'VerifyCustomer', 'ModuleId': 'm1', 'ModuleVersion': '2',
                              'Instruction': 'do verify'},
                             {'ToolName': 'ValidateOTP', 'ModuleId': 'm3', 'ModuleVersion': '5'}]}

    def stubs(self, agent_list=None, associate=None, delete_agent=None):
        self.stub('connect', {
            'describe_contact_flow_module': lambda **kw: {'ContactFlowModule': {
                'Content': json.dumps(settings_doc('desc of %s' % kw['ContactFlowModuleId']))}},
            'associate_security_profiles': associate if associate is not None else {},
            'disassociate_security_profiles': {}})
        self.stub('qconnect', {'list_ai_agents': {'aiAgentSummaries': agent_list or []},
                               'create_ai_agent': {'aiAgent': {'aiAgentId': 'agent-1'}},
                               'create_ai_agent_version': {'versionNumber': 3},
                               'delete_ai_agent': delete_agent if delete_agent is not None else {}})

    def test_create_tool_json_shape(self):
        self.stubs()
        pid, data = self.ok('AIAgent', 'Create', self.PROPS)
        self.assertEqual(pid, 'agent-1')
        self.assertEqual(data, {'AgentId': 'agent-1', 'AgentArn': AGENT_ARN, 'AgentVersion': '3'})
        kw = self.call_args('create_ai_agent')[0]
        self.assertEqual((kw['type'], kw['visibilityStatus']), ('ORCHESTRATION', 'PUBLISHED'))
        cfg = kw['configuration']['orchestrationAIAgentConfiguration']
        self.assertEqual(cfg['orchestrationAIPromptId'], 'p1:3')
        self.assertEqual(cfg['connectInstanceArn'], IARN)
        self.assertEqual(cfg['locale'], 'en_US')
        tools = {t['toolName']: t for t in cfg['toolConfigurations']}
        self.assertEqual(set(tools), {'Complete', 'Escalate', 'VerifyCustomer', 'ValidateOTP'})
        self.assertEqual(tools['Complete']['toolType'], 'RETURN_TO_CONTROL')
        self.assertEqual(tools['Escalate']['inputSchema']['required'], ['reason'])
        v = tools['VerifyCustomer']
        self.assertEqual(v['toolType'], 'MODEL_CONTEXT_PROTOCOL')
        self.assertEqual(v['toolId'], 'aws_custom_flows__m1_2')
        self.assertEqual(v['title'], 'VerifyCustomer')
        self.assertEqual(v['description'], 'desc of m1')
        self.assertEqual(v['instruction'], {'instruction': 'do verify', 'examples': []})
        self.assertEqual(v['overrideInputValues'], [])
        self.assertEqual(v['inputSchema']['properties'], {'in': {'type': 'string'}})
        self.assertEqual(v['outputSchema']['properties'], {'out': {'type': 'string'}})
        self.assertEqual(v['userInteractionConfiguration'], {'isUserConfirmationRequired': False})
        self.assertEqual(tools['ValidateOTP']['toolId'], 'aws_custom_flows__m3_5')
        self.assertEqual(tools['ValidateOTP']['instruction']['instruction'],
                         h.DEFAULT_TOOL_INSTRUCTIONS['ValidateOTP'])

    def test_create_links_security_profile_to_plain_arn_then_saved_latest_and_version(self):
        # Live, Dec 2026: without the plain (unqualified) ARN link every tool call failed
        # 'MCP tool call ... failed: Target entity not found'.
        self.stubs()
        self.ok('AIAgent', 'Create', self.PROPS)
        arns = [kw['EntityArn'] for kw in self.call_args('associate_security_profiles')]
        self.assertEqual(arns, [AGENT_ARN, AGENT_ARN + ':$SAVED', AGENT_ARN + ':$LATEST', AGENT_ARN + ':3'])
        self.assertEqual(self.call_args('associate_security_profiles')[0]['EntityType'], 'AI_AGENT')
        self.assertEqual(self.call_args('associate_security_profiles')[0]['SecurityProfiles'], [{'Id': 'sp1'}])

    def test_create_tolerates_a_rejected_qualified_link(self):
        self.stubs(associate=[{}, cerr('InvalidRequestException', 'bad'), {}])
        self.ok('AIAgent', 'Create', self.PROPS)

    def test_create_fails_when_plain_arn_link_rejected_and_cleans_up(self):
        self.stubs(associate=cerr('InvalidRequestException', 'bad'))
        self.stub('qconnect', {'list_ai_agents': {'aiAgentSummaries': []},
                               'create_ai_agent': {'aiAgent': {'aiAgentId': 'agent-1'}},
                               'create_ai_agent_version': {'versionNumber': 3},
                               'list_ai_agent_versions': {'aiAgentVersionSummaries': [{'versionNumber': 3}]}})
        pid, reason = self.bad('AIAgent', 'Create', self.PROPS)
        self.assertIn('security profile', reason)
        self.assertIn('agent-1', [kw['aiAgentId'] for kw in self.call_args('delete_ai_agent')])

    def test_create_existing_by_name_updates(self):
        self.stubs(agent_list=[{'name': self.PROPS['Name'], 'aiAgentId': 'agent-1'}])
        pid, data = self.ok('AIAgent', 'Create', self.PROPS)
        self.assertEqual(self.call_args('create_ai_agent'), [])
        self.assertEqual(len(self.call_args('update_ai_agent')), 1)

    def test_module_tool_without_version_fails(self):
        self.stubs()
        bad = dict(self.PROPS, ModuleTools=[{'ToolName': 'VerifyCustomer', 'ModuleId': 'm1'}])
        pid, reason = self.bad('AIAgent', 'Create', bad)
        self.assertIn('ModuleVersion', reason)

    def test_update_new_version_and_links(self):
        self.stubs()
        pid, data = self.ok('AIAgent', 'Update', dict(self.PROPS, PromptRef='p1:4'), old=self.PROPS, pid='agent-1')
        self.assertEqual(pid, 'agent-1')
        self.assertEqual(data['AgentVersion'], '3')
        cfg = self.call_args('update_ai_agent')[0]['configuration']['orchestrationAIAgentConfiguration']
        self.assertEqual(cfg['orchestrationAIPromptId'], 'p1:4')
        self.assertIn(AGENT_ARN + ':3', [kw['EntityArn'] for kw in self.call_args('associate_security_profiles')])

    def test_update_new_name_runs_create_path(self):
        self.stubs()
        pid, data = self.ok('AIAgent', 'Update', dict(self.PROPS, Name='other'), old=self.PROPS, pid='agent-0')
        self.assertEqual(pid, 'agent-1')
        self.assertEqual(len(self.call_args('create_ai_agent')), 1)

    def test_delete_disassociates_everything_before_deleting(self):
        self.stubs()
        self.stub('qconnect', {'list_ai_agent_versions': {'aiAgentVersionSummaries': [
            {'versionNumber': 1}, {'aiAgent': {'versionNumber': 2}}]}})
        self.ok('AIAgent', 'Delete', self.PROPS, pid='agent-1')
        dis = [kw['EntityArn'] for kw in self.call_args('disassociate_security_profiles')]
        self.assertEqual(dis, [AGENT_ARN, AGENT_ARN + ':$SAVED', AGENT_ARN + ':$LATEST',
                               AGENT_ARN + ':1', AGENT_ARN + ':2'])
        for kw in self.call_args('disassociate_security_profiles'):
            self.assertEqual(kw['SecurityProfiles'], [{'Id': 'sp1'}])
            self.assertEqual(kw['EntityType'], 'AI_AGENT')
        last_dis = max(i for i, (s, o, k) in enumerate(self.calls) if o == 'disassociate_security_profiles')
        first_del = min(i for i, (s, o, k) in enumerate(self.calls) if o == 'delete_ai_agent')
        self.assertLess(last_dis, first_del)
        self.assertEqual([(kw['aiAgentId'], kw['versionNumber']) for kw in self.call_args('delete_ai_agent_version')],
                         [('agent-1', 1), ('agent-1', 2)])
        self.assertEqual([kw['aiAgentId'] for kw in self.call_args('delete_ai_agent')], ['agent-1'])

    def test_delete_tolerates_not_associated(self):
        self.stub('connect', {'disassociate_security_profiles': [cerr('InvalidRequestException', 'not associated'),
                                                                 nf(), {}]})
        self.stub('qconnect', {'list_ai_agent_versions': {'aiAgentVersionSummaries': [{'versionNumber': 1}]}})
        self.ok('AIAgent', 'Delete', self.PROPS, pid='agent-1')
        self.assertEqual(len(self.call_args('disassociate_security_profiles')), 4)
        self.assertEqual(len(self.call_args('delete_ai_agent_version')), 1)
        self.assertEqual(len(self.call_args('delete_ai_agent')), 1)

    def test_delete_agent_not_found_is_done(self):
        self.stub('qconnect', {'list_ai_agent_versions': nf()})
        self.ok('AIAgent', 'Delete', self.PROPS, pid='agent-1')
        self.assertEqual(self.call_args('disassociate_security_profiles'), [])


# ---------------------------------------------------------------- LexBot
class LexTests(Base):
    PROPS = {'InstanceId': IID, 'BotName': 'otp-notify-otp-verify-bot', 'RoleArn': 'arn:aws:iam::%s:role/lexrole' % ACCT,
             'AssistantArn': ASSISTANT_ARN}
    ALIAS_ARN = 'arn:aws:lex:%s:%s:bot-alias/bot1/al1' % (REGION, ACCT)

    def lex(self, **over):
        resp = {'create_bot': {'botId': 'bot1'},
                'describe_bot': {'botStatus': 'Available'},
                'describe_bot_locale': [{'botLocaleStatus': 'Creating'}, {'botLocaleStatus': 'NotBuilt'},
                                        {'botLocaleStatus': 'Building'}, {'botLocaleStatus': 'Built'}],
                'create_bot_version': {'botVersion': '3'},
                'describe_bot_version': {'botStatus': 'Available'},
                'create_bot_alias': {'botAliasId': 'al1'},
                'describe_bot_alias': {'botAliasStatus': 'Available'},
                'list_bot_aliases': {'botAliasSummaries': [{'botAliasName': 'live', 'botAliasId': 'al1',
                                                            'botVersion': '3'}]}}
        resp.update(over)
        self.stub('lexv2-models', resp)

    def test_create_full_sequence(self):
        self.lex()
        self.stub('connect', {'list_bots': {'LexBots': []}})
        pid, data = self.ok('LexBot', 'Create', self.PROPS)
        self.assertEqual(pid, 'bot1')
        self.assertEqual(data, {'BotId': 'bot1', 'BotVersion': '3', 'AliasId': 'al1', 'AliasArn': self.ALIAS_ARN})
        wanted = ['create_bot', 'create_bot_locale', 'create_intent', 'build_bot_locale', 'create_bot_version',
                  'create_bot_alias']
        order = [o for o in self.ops() if o in wanted + ['associate_bot']]
        self.assertEqual(order, wanted + ['associate_bot'])
        loc = self.call_args('create_bot_locale')[0]
        self.assertEqual(loc['voiceSettings'], {'voiceId': 'Joanna', 'engine': 'neural'})
        self.assertEqual(loc['nluIntentConfidenceThreshold'], 0.4)
        intent = self.call_args('create_intent')[0]
        self.assertEqual(intent['parentIntentSignature'], 'AMAZON.QInConnectIntent')
        self.assertEqual(intent['qInConnectIntentConfiguration'],
                         {'qInConnectAssistantConfiguration': {'assistantArn': ASSISTANT_ARN}})
        self.assertEqual(self.call_args('create_bot_version')[0]['botVersionLocaleSpecification'],
                         {'en_US': {'sourceBotVersion': 'DRAFT'}})
        self.assertEqual(self.call_args('associate_bot')[0]['LexV2Bot'], {'AliasArn': self.ALIAS_ARN})
        # The Connect admin website refuses to open a bot without this tag (live, Dec 2026: 403).
        self.assertEqual(self.call_args('create_bot')[0]['botTags'],
                         {'project': 'otp-verify-sample', 'AmazonConnectEnabled': 'True'})

    def test_create_uses_console_intent_shape_and_agentic_speech_model(self):
        self.lex()
        self.stub('connect', {'list_bots': {'LexBots': []}})
        self.ok('LexBot', 'Create', self.PROPS)
        intent = self.call_args('create_intent')[0]
        self.assertEqual(intent['intentName'], 'AmazonQinConnect')
        hook = intent['fulfillmentCodeHook']
        self.assertEqual(hook['postFulfillmentStatusSpecification']['successNextStep'],
                         {'dialogAction': {'type': 'EndConversation'}})
        self.assertEqual(self.call_args('create_bot_locale')[0]['speechRecognitionSettings'],
                         {'speechModelPreference': 'Advanced'})

    def test_create_locale_falls_back_when_sdk_lacks_speech_settings(self):
        from botocore.exceptions import ParamValidationError
        self.lex(create_bot_locale=[ParamValidationError(report='Unknown parameter speechRecognitionSettings'), {}])
        self.stub('connect', {'list_bots': {'LexBots': []}})
        self.ok('LexBot', 'Create', self.PROPS)
        calls = self.call_args('create_bot_locale')
        self.assertEqual(len(calls), 2)
        self.assertNotIn('speechRecognitionSettings', calls[1])

    def test_update_tags_existing_bot_for_connect(self):
        self.lex()
        self.stub('connect', {'list_bots': {'LexBots': [{'LexV2Bot': {'AliasArn': self.ALIAS_ARN}}]}})
        self.ok('LexBot', 'Update', self.PROPS, old=self.PROPS, pid='bot1')
        kw = self.call_args('tag_resource')[0]
        self.assertEqual(kw['resourceARN'], 'arn:aws:lex:%s:%s:bot/bot1' % (REGION, ACCT))
        self.assertEqual(kw['tags']['AmazonConnectEnabled'], 'True')

    def test_new_version_and_alias_not_found_yet_are_waited_for(self):
        # Live, Dec 2026: DescribeBotVersion right after CreateBotVersion returned ResourceNotFoundException.
        self.lex(describe_bot_version=[nf(), {'botStatus': 'Versioning'}, {'botStatus': 'Available'}],
                 describe_bot_alias=[nf(), {'botAliasStatus': 'Available'}])
        self.stub('connect', {'list_bots': {'LexBots': []}})
        pid, data = self.ok('LexBot', 'Create', self.PROPS)
        self.assertEqual(data['BotVersion'], '3')
        self.assertEqual(len(self.call_args('describe_bot_version')), 3)
        self.assertEqual(len(self.call_args('describe_bot_alias')), 2)

    def test_create_skips_association_when_already_listed(self):
        self.lex()
        self.stub('connect', {'list_bots': {'LexBots': [{'LexV2Bot': {'AliasArn': self.ALIAS_ARN}}]}})
        self.ok('LexBot', 'Create', self.PROPS)
        self.assertEqual(self.call_args('associate_bot'), [])

    def test_create_retries_role_propagation(self):
        self.lex(create_bot=[cerr('ValidationException', 'The role cannot be assumed'),
                             cerr('ValidationException', 'Role is not assumable yet'), {'botId': 'bot1'}])
        self.ok('LexBot', 'Create', self.PROPS)
        self.assertEqual(len(self.call_args('create_bot')), 3)

    def test_create_build_failure_fails_and_removes_bot(self):
        self.lex(describe_bot_locale=[{'botLocaleStatus': 'NotBuilt'},
                                      {'botLocaleStatus': 'Failed', 'failureReasons': ['no access to session']}])
        pid, reason = self.bad('LexBot', 'Create', self.PROPS)
        self.assertIn('no access to session', reason)
        # The failure carries the real bot ID so the rollback Delete removes the bot and waits for it.
        self.assertEqual(pid, 'bot1')
        self.assertEqual(self.call_args('delete_bot'), [])

    def test_rollback_delete_after_failed_create_removes_bot(self):
        self.lex(describe_bot=[{'botStatus': 'Versioning'}, {'botStatus': 'Deleting'}, nf()],
                 delete_bot=[cerr('PreconditionFailedException', 'bot is versioning'), {}])
        self.stub('connect', {'list_bots': {'LexBots': []}})
        self.ok('LexBot', 'Delete', self.PROPS, pid='bot1')
        self.assertEqual(len(self.call_args('delete_bot')), 2)
        self.assertEqual(len(self.call_args('describe_bot')), 3)

    def test_create_removes_leftover_bot_from_this_sample_first(self):
        # Live, Dec 2026: CreateBot answered 'Bot with name otp-notify-otp-verify-bot already exists'.
        self.lex(list_bots={'botSummaries': [{'botName': 'otp-notify-otp-verify-bot', 'botId': 'old1'}]},
                 describe_bot=[{'botStatus': 'Available', 'description': h.LEX_BOT_DESCRIPTION},
                               {'botStatus': 'Available'}, nf(), {'botStatus': 'Available'}])
        self.stub('connect', {'list_bots': {'LexBots': [
            {'LexV2Bot': {'AliasArn': 'arn:aws:lex:%s:%s:bot-alias/old1/x1' % (REGION, ACCT)}},
            {'LexV2Bot': {'AliasArn': 'arn:aws:lex:%s:%s:bot-alias/other/y1' % (REGION, ACCT)}}]}})
        pid, data = self.ok('LexBot', 'Create', self.PROPS)
        self.assertEqual(pid, 'bot1')
        self.assertEqual(self.call_args('delete_bot')[0]['botId'], 'old1')
        self.assertEqual([k['LexV2Bot']['AliasArn'] for k in self.call_args('disassociate_bot')],
                         ['arn:aws:lex:%s:%s:bot-alias/old1/x1' % (REGION, ACCT)])
        self.assertLess(self.index_of('delete_bot'), self.index_of('create_bot'))

    def test_create_leftover_bot_still_deleting_is_waited_for(self):
        self.lex(list_bots={'botSummaries': [{'botName': 'otp-notify-otp-verify-bot', 'botId': 'old1'}]},
                 describe_bot=[{'botStatus': 'Deleting'}, {'botStatus': 'Deleting'}, {'botStatus': 'Deleting'},
                               nf(), {'botStatus': 'Available'}])
        self.stub('connect', {'list_bots': {'LexBots': []}})
        self.ok('LexBot', 'Create', self.PROPS)
        self.assertEqual(self.call_args('delete_bot'), [])
        self.assertEqual(len(self.call_args('create_bot')), 1)

    def test_create_refuses_foreign_bot_with_same_name(self):
        self.lex(list_bots={'botSummaries': [{'botName': 'otp-notify-otp-verify-bot', 'botId': 'zz9'}]},
                 describe_bot={'botStatus': 'Available', 'description': 'someone else'})
        pid, reason = self.bad('LexBot', 'Create', self.PROPS)
        self.assertIn('already exists', reason)
        self.assertEqual(self.call_args('create_bot'), [])
        self.assertEqual(self.call_args('delete_bot'), [])

    def test_update_nothing_changed_returns_data_without_rebuild(self):
        self.lex()
        self.stub('connect', {'list_bots': {'LexBots': [{'LexV2Bot': {'AliasArn': self.ALIAS_ARN}}]}})
        pid, data = self.ok('LexBot', 'Update', self.PROPS, old=self.PROPS, pid='bot1')
        self.assertEqual(pid, 'bot1')
        self.assertEqual(data['AliasArn'], self.ALIAS_ARN)
        self.assertEqual(data['BotVersion'], '3')
        self.assertEqual(self.call_args('build_bot_locale'), [])

    def test_update_role_change_rebuilds_and_moves_alias(self):
        self.lex(describe_bot_locale={'botLocaleStatus': 'Built'}, create_bot_version={'botVersion': '4'})
        self.stub('connect', {'list_bots': {'LexBots': [{'LexV2Bot': {'AliasArn': self.ALIAS_ARN}}]}})
        pid, data = self.ok('LexBot', 'Update', dict(self.PROPS, RoleArn='arn:aws:iam::%s:role/new' % ACCT),
                            old=self.PROPS, pid='bot1')
        self.assertEqual(data['BotVersion'], '4')
        self.assertEqual(self.call_args('update_bot')[0]['roleArn'], 'arn:aws:iam::%s:role/new' % ACCT)
        self.assertEqual(self.call_args('update_bot_alias')[0]['botVersion'], '4')
        self.assertEqual(self.call_args('update_intent'), [])

    def test_update_assistant_change_updates_intent(self):
        self.lex(describe_bot_locale={'botLocaleStatus': 'Built'}, create_bot_version={'botVersion': '4'},
                 list_intents={'intentSummaries': [{'intentName': 'AIAgentIntent', 'intentId': 'i1'}]})
        self.stub('connect', {'list_bots': {'LexBots': [{'LexV2Bot': {'AliasArn': self.ALIAS_ARN}}]}})
        self.ok('LexBot', 'Update', dict(self.PROPS, AssistantArn='arn:aws:wisdom:us-west-2:%s:assistant/new' % ACCT),
                old=self.PROPS, pid='bot1')
        kw = self.call_args('update_intent')[0]
        self.assertEqual(kw['intentId'], 'i1')
        self.assertEqual(kw['qInConnectIntentConfiguration']['qInConnectAssistantConfiguration']['assistantArn'],
                         'arn:aws:wisdom:us-west-2:%s:assistant/new' % ACCT)

    def test_update_new_bot_name_runs_create_path(self):
        self.lex(create_bot={'botId': 'bot2'})
        self.stub('connect', {'list_bots': {'LexBots': []}})
        pid, data = self.ok('LexBot', 'Update', dict(self.PROPS, BotName='other'), old=self.PROPS, pid='bot1')
        self.assertEqual(pid, 'bot2')

    def test_delete_disassociates_then_deletes_and_waits(self):
        self.lex(describe_bot=[{'botStatus': 'Available'}, {'botStatus': 'Deleting'}, nf()])
        self.stub('connect', {'list_bots': {'LexBots': [{'LexV2Bot': {'AliasArn': self.ALIAS_ARN}}]}})
        self.ok('LexBot', 'Delete', self.PROPS, pid='bot1')
        self.assertEqual(self.call_args('disassociate_bot')[0]['LexV2Bot'], {'AliasArn': self.ALIAS_ARN})
        self.assertLess(self.index_of('disassociate_bot'), self.index_of('delete_bot'))
        self.assertTrue(self.call_args('delete_bot')[0]['skipResourceInUseCheck'])
        self.assertEqual(len(self.call_args('describe_bot')), 3)

    def test_delete_not_found_is_done(self):
        self.lex(describe_bot=nf(), delete_bot=nf())
        self.ok('LexBot', 'Delete', self.PROPS, pid='bot1')


# ---------------------------------------------------------------- ContactFlow
class ContactFlowTests(Base):
    PROPS = {'InstanceId': IID, 'Name': 'OTP-Verify-Inbound-Voice', 'Content': '{"Version":"2019-10-30"}',
             'Description': 'd'}
    FARN = IARN + '/contact-flow/f1'

    def test_create_retries_invalid_flow_while_association_propagates(self):
        self.stub('connect', {'create_contact_flow': [cerr('InvalidContactFlowException', 'bot not ready'),
                                                      {'ContactFlowId': 'f1', 'ContactFlowArn': self.FARN}]})
        pid, data = self.ok('ContactFlow', 'Create', self.PROPS)
        self.assertEqual(pid, 'f1')
        self.assertEqual(data, {'FlowId': 'f1', 'FlowArn': self.FARN})
        kw = self.call_args('create_contact_flow')[0]
        self.assertEqual((kw['Type'], kw['Status']), ('CONTACT_FLOW', 'PUBLISHED'))
        self.assertEqual(len(self.call_args('create_contact_flow')), 2)

    def test_create_final_failure_reports_problems(self):
        self.stub('connect', {'create_contact_flow': cerr('InvalidContactFlowException', 'invalid',
                                                          problems=[{'message': 'Lex alias missing'}])})
        pid, reason = self.bad('ContactFlow', 'Create', self.PROPS)
        self.assertIn('Lex alias missing', reason)
        self.assertEqual(len(self.call_args('create_contact_flow')), 5)

    def test_update_content(self):
        pid, data = self.ok('ContactFlow', 'Update', dict(self.PROPS, Content='{"x":1}'), old=self.PROPS, pid='f1')
        self.assertEqual(pid, 'f1')
        self.assertEqual(self.call_args('update_contact_flow_content')[0]['ContactFlowId'], 'f1')
        self.assertEqual(data['FlowId'], 'f1')

    def test_update_new_name_runs_create_path(self):
        self.stub('connect', {'create_contact_flow': {'ContactFlowId': 'f2', 'ContactFlowArn': 'arn:f2'}})
        pid, data = self.ok('ContactFlow', 'Update', dict(self.PROPS, Name='n2'), old=self.PROPS, pid='f1')
        self.assertEqual(pid, 'f2')

    def test_delete_matches_full_arn_flow_id_and_disassociates(self):
        self.stub('connect', {'list_flow_associations': {'FlowAssociationSummaryList': [
            {'ResourceId': 'arn:aws:connect:%s:%s:phone-number/ph1' % (REGION, ACCT), 'FlowId': self.FARN},
            {'ResourceId': 'ph2', 'FlowId': IARN + '/contact-flow/other'}]}})
        self.ok('ContactFlow', 'Delete', self.PROPS, pid='f1')
        dis = self.call_args('disassociate_phone_number_contact_flow')
        self.assertEqual([kw['PhoneNumberId'] for kw in dis], ['ph1'])
        self.assertLess(self.index_of('disassociate_phone_number_contact_flow'), self.index_of('delete_contact_flow'))
        self.assertEqual(self.call_args('delete_contact_flow')[0]['ContactFlowId'], 'f1')

    def test_delete_not_found_is_done(self):
        self.stub('connect', {'list_flow_associations': nf(), 'delete_contact_flow': nf()})
        self.ok('ContactFlow', 'Delete', self.PROPS, pid='f1')


# ---------------------------------------------------------------- PhoneNumberFlow
class PhoneTests(Base):
    PROPS = {'InstanceId': IID, 'PhoneNumberId': 'ph1', 'FlowId': 'f-new'}

    def assoc(self, flow_arn):
        return {'FlowAssociationSummaryList': [
            {'ResourceId': 'arn:aws:connect:%s:%s:phone-number/ph1' % (REGION, ACCT), 'FlowId': flow_arn},
            {'ResourceId': 'ph2', 'FlowId': IARN + '/contact-flow/zzz'}]}

    def test_create_captures_previous_flow_from_full_arn(self):
        self.stub('connect', {'list_flow_associations': self.assoc(IARN + '/contact-flow/f-old')})
        pid, data = self.ok('PhoneNumberFlow', 'Create', self.PROPS)
        self.assertEqual(pid, 'phone:ph1:prev=f-old')
        kw = self.call_args('associate_phone_number_contact_flow')[0]
        self.assertEqual((kw['PhoneNumberId'], kw['ContactFlowId']), ('ph1', 'f-new'))

    def test_create_already_on_our_flow_means_nothing_to_restore(self):
        self.stub('connect', {'list_flow_associations': self.assoc(IARN + '/contact-flow/f-new')})
        pid, data = self.ok('PhoneNumberFlow', 'Create', self.PROPS)
        self.assertEqual(pid, 'phone:ph1:prev=none')

    def test_create_no_association_means_none(self):
        self.stub('connect', {'list_flow_associations': {'FlowAssociationSummaryList': []}})
        pid, data = self.ok('PhoneNumberFlow', 'Create', self.PROPS)
        self.assertEqual(pid, 'phone:ph1:prev=none')

    def test_update_same_phone_reassociates_and_keeps_id(self):
        pid, data = self.ok('PhoneNumberFlow', 'Update', dict(self.PROPS, FlowId='f-newer'), old=self.PROPS,
                            pid='phone:ph1:prev=f-old')
        self.assertEqual(pid, 'phone:ph1:prev=f-old')
        self.assertEqual(self.call_args('associate_phone_number_contact_flow')[0]['ContactFlowId'], 'f-newer')
        self.assertEqual(self.call_args('list_flow_associations'), [])

    def test_update_different_phone_runs_create_path(self):
        self.stub('connect', {'list_flow_associations': self.assoc(IARN + '/contact-flow/f-old')})
        pid, data = self.ok('PhoneNumberFlow', 'Update', dict(self.PROPS, PhoneNumberId='ph2'), old=self.PROPS,
                            pid='phone:ph1:prev=f-old')
        self.assertEqual(pid, 'phone:ph2:prev=zzz')

    def test_delete_restores_previous_flow(self):
        self.ok('PhoneNumberFlow', 'Delete', self.PROPS, pid='phone:ph1:prev=f-old')
        kw = self.call_args('associate_phone_number_contact_flow')[0]
        self.assertEqual((kw['PhoneNumberId'], kw['ContactFlowId']), ('ph1', 'f-old'))
        self.assertEqual(self.call_args('disassociate_phone_number_contact_flow'), [])

    def test_delete_previous_flow_gone_disassociates(self):
        self.stub('connect', {'describe_contact_flow': nf()})
        self.ok('PhoneNumberFlow', 'Delete', self.PROPS, pid='phone:ph1:prev=f-old')
        self.assertEqual(self.call_args('associate_phone_number_contact_flow'), [])
        self.assertEqual(len(self.call_args('disassociate_phone_number_contact_flow')), 1)

    def test_delete_without_previous_disassociates(self):
        self.ok('PhoneNumberFlow', 'Delete', self.PROPS, pid='phone:ph1:prev=none')
        self.assertEqual(len(self.call_args('disassociate_phone_number_contact_flow')), 1)

    def test_delete_not_found_is_done(self):
        self.stub('connect', {'disassociate_phone_number_contact_flow': nf()})
        self.ok('PhoneNumberFlow', 'Delete', self.PROPS, pid='phone:ph1:prev=none')


# ---------------------------------------------------------------- handler contract
class HandlerTests(Base):
    def test_unknown_action_fails_on_create_update_and_delete(self):
        for rtype, pid in (('Create', None), ('Update', 'x'), ('Delete', 'x')):
            status, rpid, data, reason = self.run_event('Nope', rtype, {}, old={}, pid=pid)
            self.assertEqual(status, 'FAILED')
            self.assertIn('Unknown Action', reason)

    def test_missing_property_fails_with_name(self):
        pid, reason = self.bad('EmptyBucket', 'Create', {})
        self.assertIn('BucketName', reason)

    def test_create_failure_reports_provisional_id_and_delete_of_it_succeeds(self):
        self.stub('connect', {'create_contact_flow': cerr('AccessDeniedException', 'denied')})
        pid, reason = self.bad('ContactFlow', 'Create', ContactFlowTests.PROPS)
        self.assertTrue(pid.startswith('new:'))
        self.ok('ContactFlow', 'Delete', ContactFlowTests.PROPS, pid=pid)

    def test_delete_failure_keeps_physical_id(self):
        self.stub('s3', {'delete_object': cerr('AccessDenied', 'no')})
        pid, reason = self.bad('PutS3Object', 'Delete', {'BucketName': 'b', 'Key': 'k', 'Body': 'x'}, pid='s3://b/k')
        self.assertEqual(pid, 's3://b/k')

    def test_global_not_found_on_delete_is_done(self):
        self.stub('connect', {'delete_security_profile': nf()})
        self.ok('AIAgentSecurityProfile', 'Delete', SecurityProfileTests.PROPS, pid='sp1')

    def test_oversized_data_is_dropped_not_the_response(self):
        big = {'EmptyBucket': (lambda c: 'big', lambda c: {'x': 'y' * 5000}, h.noop, lambda c: None)}
        with mock.patch.dict(h.ACTIONS, big):
            pid, data = self.ok('EmptyBucket', 'Create', {})
        self.assertEqual(data, {})

    def test_timer_guard_sends_one_failed_response(self):
        released = threading.Event()

        def slow(c):
            released.wait(5)
            return {'late': 'yes'}
        orig_put = h._http_put.side_effect

        def put(url, body):
            released.set()
            return orig_put(url, body)
        h._http_put.side_effect = put
        with mock.patch.dict(h.ACTIONS, {'Slow': (lambda c: 'slow-id', slow, h.noop, lambda c: None)}):
            status, pid, data, reason = self.run_event('Slow', 'Create', {}, ms=30200)
        self.assertEqual(status, 'FAILED')
        self.assertIn('timed out', reason)
        self.assertEqual(pid, 'slow-id')

    def test_send_never_raises_when_the_callback_url_fails(self):
        h._http_put.side_effect = OSError('network down')
        state = {'sent': False, 'lock': threading.Lock()}
        self.assertFalse(h.send({'ResponseURL': 'u'}, FakeContext(), state, 'SUCCESS', 'OK', 'pid'))
        self.assertTrue(state['sent'])

    def test_every_action_is_in_the_permissions_table(self):
        self.assertEqual(set(h.ACTIONS), set(h.PERMISSIONS_BY_ACTION))
        for name, entry in h.ACTIONS.items():
            self.assertEqual(len(entry), 4, name)
            self.assertTrue(all(callable(f) for f in entry), name)

    def test_all_actions_are_the_plan_list(self):
        self.assertEqual(set(h.ACTIONS), {
            'Discover', 'EmptyBucket', 'PutS3Object', 'AppFlowIntegration', 'SeedProfileWait', 'Pipe',
            'EventIntegration', 'BucketNotification', 'LambdaAssociation', 'FlowModuleTool', 'QConnectAssistant',
            'AIPrompt', 'AIAgentSecurityProfile', 'AIAgent', 'LexBot', 'ContactFlow', 'PhoneNumberFlow'})

    def test_permissions_cover_both_wisdom_and_qconnect_prefixes(self):
        acts = h.all_iam_actions()
        self.assertIn('wisdom:CreateAIAgent', acts)
        self.assertIn('qconnect:CreateAIAgent', acts)
        self.assertIn('connect:DisassociateSecurityProfiles', acts)
        self.assertIn('connect:ListFlowAssociations', acts)
        self.assertEqual(len(acts), len(set(acts)))
        for a in acts:
            self.assertRegex(a, r'^[a-z0-9-]+:[A-Za-z0-9*]+$')

    def test_security_profile_permissions_constant(self):
        self.assertIn('ContactFlowModules.Execute', h.SP_PERMISSIONS)

    def test_new_files_have_no_em_dash_or_real_account_ids(self):
        here = os.path.dirname(os.path.abspath(__file__))
        for path in (os.path.join(here, '..', 'otp_helper.py'), os.path.abspath(__file__)):
            with open(path, encoding='utf-8') as f:
                text = f.read()
            self.assertNotIn(chr(0x2014), text, path)
            self.assertNotIn('7031' + '38999270', text, path)


if __name__ == '__main__':
    unittest.main()
