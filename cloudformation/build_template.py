#!/usr/bin/env python3
"""Generate otp-verify-caller.yaml from otp-verify-caller.skeleton.yaml.

Usage (run from the sample root, or anywhere):
    py cloudformation\\build_template.py           write the generated template
    py cloudformation\\build_template.py --check   regenerate in memory, fail if the file on disk differs

Markers in the skeleton (each on its own line; the indentation of the marker line is the
indentation of the inserted lines; paths are relative to the sample root, the parent of the
cloudformation folder):
    #@@FILE <relpath>@@           raw text block (helper code, OTP Lambdas, prompt, seed CSV)
    #@@JSON <relpath> <profile>@@ minified JSON with substitutions to Fn::Sub variables;
                                  profile is 'module' or 'flow'
    #@@CSVCOLS <relpath>@@        the header row of a CSV as a YAML list

Assertions (any failure exits 1): no U+2014 anywhere, no source placeholders left except the
pipe input template <$.data>, flow-module Identifier UUIDs unchanged, only known Fn::Sub
variables in the JSON blobs, no real-looking account IDs or phone numbers, and a strict
parse of the generated template (CloudFormation tags, duplicate keys rejected) that also
checks the embedded blobs against their source files.
"""
import copy
import csv
import io
import json
import os
import re
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SKELETON = os.path.join(HERE, 'otp-verify-caller.skeleton.yaml')
OUTPUT = os.path.join(HERE, 'otp-verify-caller.yaml')
EM_DASH = '\u2014'
MARKER = re.compile(r'^(?P<indent>[ ]*)#@@(?P<kind>FILE|JSON|CSVCOLS) (?P<path>\S+)(?: (?P<profile>\S+))?@@[ ]*$')

GEN_FN = 'otp-notify-generate-and-send-otp'
VAL_FN = 'otp-notify-validate-otp'
# plain string replacements applied inside JSON string values
MODULE_SUBS = [
    ('arn:aws:lambda:<REGION>:<ACCOUNT_ID>:function:%s' % GEN_FN, '${GenerateOtpFunction.Arn}'),
    ('arn:aws:lambda:<REGION>:<ACCOUNT_ID>:function:%s' % VAL_FN, '${ValidateOtpFunction.Arn}'),
]
# value of a "displayName" key -> Ref of the function (the physical name carries the suffix)
MODULE_DISPLAY_NAMES = {GEN_FN: '${GenerateOtpFunction}', VAL_FN: '${ValidateOtpFunction}'}
# 08-inbound-flow.sh appends :$LATEST to the agent ARN when it fills the placeholder
FLOW_SUBS = [
    ('<ASSISTANT_ARN>', '${Assistant.AssistantArn}'),
    ('<AI_AGENT_ARN>', '${AIAgent.AgentArn}:$LATEST'),
    ('<LEX_BOT_ALIAS_ARN>', '${LexBot.AliasArn}'),
    ('<QUEUE_ARN>', '${Discover.QueueArn}'),
    ('<TTS_VOICE>', '${TtsVoice}'),
    ('<TTS_ENGINE>', '${TtsEngine}'),
]
ALLOWED_VARS = {
    'module': {'GenerateOtpFunction.Arn', 'ValidateOtpFunction.Arn', 'GenerateOtpFunction', 'ValidateOtpFunction'},
    'flow': {'Assistant.AssistantArn', 'AIAgent.AgentArn', 'LexBot.AliasArn', 'Discover.QueueArn',
             'TtsVoice', 'TtsEngine'},
}
PLACEHOLDER = re.compile(r'<[A-Z][A-Z_]{2,}>')
SUB_VAR = re.compile(r'\$\{([^}]*)\}')


class BuildError(Exception):
    pass


def read_text(rel):
    path = os.path.join(ROOT, *rel.split('/'))
    if not os.path.isfile(path):
        raise BuildError('marker source not found: %s' % rel)
    with open(path, encoding='utf-8', newline='') as f:
        return f.read().replace('\r\n', '\n')


def indent_block(text, indent):
    out = []
    for line in text.split('\n'):
        out.append(indent + line if line.strip() else '')
    return out


def file_marker(indent, rel):
    text = read_text(rel)
    if not text.endswith('\n'):
        raise BuildError('%s must end with a newline' % rel)
    if '\t' in text.split('\n', 1)[0]:
        raise BuildError('%s: tab in the first line' % rel)
    if text.startswith((' ', '\n')):
        raise BuildError('%s: a literal block must not start with a space or blank line' % rel)
    return indent_block(text[:-1], indent)


def csvcols_marker(indent, rel):
    text = read_text(rel)
    header = next(csv.reader(io.StringIO(text)))
    if not header or any(not h.strip() for h in header):
        raise BuildError('%s: bad CSV header' % rel)
    return [indent + '- ' + h.strip() for h in header]


def walk_identifiers(node, found):
    if isinstance(node, dict):
        if 'Identifier' in node:
            found.append(node['Identifier'])
        for v in node.values():
            walk_identifiers(v, found)
    elif isinstance(node, list):
        for v in node:
            walk_identifiers(v, found)
    return found


def substitute(node, profile, counts):
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if profile == 'module' and k == 'displayName' and isinstance(v, str) and v in MODULE_DISPLAY_NAMES:
                counts['display:' + v] = counts.get('display:' + v, 0) + 1
                out[k] = MODULE_DISPLAY_NAMES[v]
            else:
                out[k] = substitute(v, profile, counts)
        return out
    if isinstance(node, list):
        return [substitute(v, profile, counts) for v in node]
    if isinstance(node, str):
        subs = MODULE_SUBS if profile == 'module' else FLOW_SUBS
        for old, new in subs:
            if old in node:
                counts[old] = counts.get(old, 0) + 1
                node = node.replace(old, new)
        return node
    return node


def json_marker(indent, rel, profile):
    if profile not in ('module', 'flow'):
        raise BuildError('%s: unknown JSON profile %r' % (rel, profile))
    source = json.loads(read_text(rel))
    counts = {}
    result = substitute(copy.deepcopy(source), profile, counts)
    if walk_identifiers(source, []) != walk_identifiers(result, []):
        raise BuildError('%s: Identifier values changed' % rel)
    if profile == 'module':
        name = os.path.basename(rel)
        want = {'GenerateAndSendOTP.json': [MODULE_SUBS[0][0], 'display:' + GEN_FN],
                'ValidateOTP.json': [MODULE_SUBS[1][0], 'display:' + VAL_FN],
                'VerifyCustomer.json': []}.get(name)
        if want is None:
            raise BuildError('%s: unexpected module file' % rel)
        for key in want:
            if not counts.get(key):
                raise BuildError('%s: expected substitution %r did not happen' % (rel, key))
        if set(counts) - set(want):
            raise BuildError('%s: unexpected substitutions %s' % (rel, sorted(set(counts) - set(want))))
    else:
        for old, _ in FLOW_SUBS:
            if not counts.get(old):
                raise BuildError('%s: placeholder %s not found in the flow' % (rel, old))
    line = json.dumps(result, separators=(',', ':'), ensure_ascii=False)
    for m in PLACEHOLDER.finditer(line):
        raise BuildError('%s: source placeholder left: %s' % (rel, m.group(0)))
    for m in SUB_VAR.finditer(line):
        if m.group(1) not in ALLOWED_VARS[profile]:
            raise BuildError('%s: unexpected Fn::Sub variable ${%s}' % (rel, m.group(1)))
    json.loads(line)  # still valid JSON
    return [indent + line]


def expand(skeleton_text):
    out = []
    used = 0
    for lineno, raw in enumerate(skeleton_text.split('\n'), 1):
        if raw.lstrip().startswith('#@@') and raw.strip() != '' and 'generator markers' not in raw:
            m = MARKER.match(raw)
            if not m:
                raise BuildError('skeleton line %d: malformed marker: %s' % (lineno, raw))
            kind, indent, path = m.group('kind'), m.group('indent'), m.group('path')
            if kind == 'FILE':
                out.extend(file_marker(indent, path))
            elif kind == 'CSVCOLS':
                out.extend(csvcols_marker(indent, path))
            else:
                out.extend(json_marker(indent, path, m.group('profile') or ''))
            used += 1
        else:
            out.append(raw)
    if used == 0:
        raise BuildError('no markers found in the skeleton')
    return '\n'.join(out)


# ------------------------------------------------------------------ assertions on the result
def check_text(text):
    if EM_DASH in text:
        raise BuildError('generated template contains U+2014')
    for m in PLACEHOLDER.finditer(text):
        raise BuildError('source placeholder left in the template: %s' % m.group(0))
    for m in re.finditer(r'(?<!\d)\d{12}(?!\d)', text):
        if m.group(0) != '123456789012':
            raise BuildError('12-digit number that is not the sample account ID: %s' % m.group(0))
    for m in re.finditer(r'\+\d{10,15}', text):
        if not re.fullmatch(r'\+1\d{3}555\d{4}', m.group(0)):
            raise BuildError('phone number that is not a 555 number: %s' % m.group(0))
    if '\t' in text:
        raise BuildError('generated template contains a tab')
    if '\r' in text:
        raise BuildError('generated template contains a carriage return')


# ------------------------------------------------------------------ strict parse
class StrictLoader(yaml.SafeLoader):
    pass


def _construct_mapping(loader, node, deep=False):
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None, None, 'duplicate key %r' % (key,), key_node.start_mark)
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def _value(loader, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_mapping(node, deep=True)


def _tag(name, long_name):
    def ctor(loader, node):
        return {long_name: _value(loader, node)}
    StrictLoader.add_constructor('!' + name, ctor)


for _n in ('Sub', 'Join', 'Select', 'Split', 'If', 'Equals', 'Not', 'And', 'Or', 'FindInMap', 'ImportValue',
           'Base64', 'Cidr', 'GetAZs', 'Transform', 'Length', 'ToJsonString'):
    _tag(_n, 'Fn::' + _n)
_tag('Ref', 'Ref')
_tag('Condition', 'Condition')


def _getatt(loader, node):
    v = _value(loader, node)
    if isinstance(v, str):
        v = v.split('.', 1)
    return {'Fn::GetAtt': v}


StrictLoader.add_constructor('!GetAtt', _getatt)


def strict_load(text):
    """Parse a CloudFormation YAML text; raises on duplicate keys, unknown tags and syntax errors."""
    return yaml.load(text, Loader=StrictLoader)


def sub_text(value):
    """The string inside an {'Fn::Sub': ...} node (or the plain string)."""
    if isinstance(value, dict) and 'Fn::Sub' in value:
        value = value['Fn::Sub']
        if isinstance(value, list):
            value = value[0]
    return value


def check_parsed(doc):
    res = doc.get('Resources')
    if not isinstance(res, dict) or not res:
        raise BuildError('no Resources in the parsed template')
    for key in ('AWSTemplateFormatVersion', 'Description', 'Metadata', 'Parameters', 'Conditions', 'Outputs'):
        if key not in doc:
            raise BuildError('missing section %s' % key)
    if not str(doc['Description']).startswith('AI-Agent-Caller-OTP-Verify:'):
        raise BuildError("Description must start with 'AI-Agent-Caller-OTP-Verify:'")

    def same(actual, rel, label):
        if actual != read_text(rel):
            raise BuildError('%s differs from %s' % (label, rel))

    same(res['HelperFunction']['Properties']['Code']['ZipFile'], 'cloudformation/helper/otp_helper.py', 'HelperFunction code')
    same(res['GenerateOtpFunction']['Properties']['Code']['ZipFile'], 'cloudformation/lambda/generate_and_send_otp.py', 'GenerateOtpFunction code')
    same(res['ValidateOtpFunction']['Properties']['Code']['ZipFile'], 'cloudformation/lambda/validate_otp.py', 'ValidateOtpFunction code')
    same(res['DropFunction']['Properties']['Code']['ZipFile'], 'cloudformation/lambda/profile_drop_csv.py', 'DropFunction code')
    same(res['SeedCsvObject']['Properties']['Body'], 'scripts/data/sample-otp-profiles.csv', 'SeedCsvObject body')
    same(res['AIPrompt']['Properties']['Text'], 'scripts/AIAgent/otp-verify-self-service-prompt.yaml', 'AIPrompt text')
    header = next(csv.reader(io.StringIO(read_text('scripts/data/sample-otp-profiles.csv'))))
    if res['AppFlowImport']['Properties']['Columns'] != header:
        raise BuildError('AppFlowImport Columns differ from the seed CSV header')
    for logical, rel in (('ModuleVerifyCustomer', 'VerifyCustomer'), ('ModuleGenerateAndSendOtp', 'GenerateAndSendOTP'),
                         ('ModuleValidateOtp', 'ValidateOTP'), ('InboundFlow', None)):
        content = sub_text(res[logical]['Properties']['Content'])
        probe = SUB_VAR.sub('x', content)
        parsed = json.loads(probe)
        if rel:
            src = json.loads(read_text('scripts/FlowModuleTools/%s.json' % rel))
            if walk_identifiers(src, []) != walk_identifiers(parsed, []):
                raise BuildError('%s: Identifier values differ from the source module' % logical)
    for name, r in res.items():
        if 'Type' not in r:
            raise BuildError('resource %s has no Type' % name)
        if r['Type'].startswith('Custom::'):
            if 'Action' not in r.get('Properties', {}):
                raise BuildError('custom resource %s has no Action' % name)
            if r['Properties'].get('ServiceTimeout') != 900:
                raise BuildError('custom resource %s needs ServiceTimeout 900' % name)


def build():
    with open(SKELETON, encoding='utf-8', newline='') as f:
        skeleton = f.read().replace('\r\n', '\n')
    text = expand(skeleton)
    if not text.endswith('\n'):
        text += '\n'
    check_text(text)
    check_parsed(strict_load(text))
    return text


def main(argv):
    check = '--check' in argv
    unknown = [a for a in argv if a not in ('--check',)]
    if unknown:
        print('usage: build_template.py [--check]', file=sys.stderr)
        return 2
    try:
        text = build()
    except (BuildError, yaml.YAMLError) as e:
        print('build failed: %s' % e, file=sys.stderr)
        return 1
    data = text.encode('utf-8')
    if check:
        try:
            with open(OUTPUT, 'rb') as f:
                current = f.read()
        except FileNotFoundError:
            print('otp-verify-caller.yaml is missing; run build_template.py', file=sys.stderr)
            return 1
        if current != data:
            print('otp-verify-caller.yaml is out of date; run py cloudformation\\build_template.py', file=sys.stderr)
            return 1
        print('OK: otp-verify-caller.yaml matches the skeleton and sources (%d bytes)' % len(data))
        return 0
    with open(OUTPUT, 'wb') as f:
        f.write(data)
    print('wrote %s (%d bytes)' % (OUTPUT, len(data)))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
