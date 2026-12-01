"""Execute all CLI routes against a protocol fixture; live provider test is separate."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SERVER = '''import json, sys, time
mode = sys.argv[1]
count = 0
branches = []
for line in sys.stdin:
    q = json.loads(line); method = q['method']
    if 'id' not in q: continue
    if method == 'initialize':
        result = {'serverInfo': {'name': 'wrong' if mode == 'wrong-server' else 'sequential-thinking-server', 'version': '2.2.0'}}
    elif method == 'tools/list':
        result = {'tools': [] if mode == 'missing' else [{'name': 'sequentialthinking'}]}
    elif method == 'tools/call':
        if mode == 'hang': time.sleep(30)
        count += 1; s = q['params']['arguments']
        if s.get('branchId'): branches.append(s['branchId'])
        value = {'thoughtNumber': 99 if mode == 'mismatch' else s['thoughtNumber'],
                 'totalThoughts': max(s['totalThoughts'],s['thoughtNumber']),
                 'nextThoughtNeeded': s['nextThoughtNeeded'], 'branches': branches,
                 'thoughtHistoryLength': 1 if mode == 'history' else count}
        result = {'content':[{'type':'text','text':json.dumps(value)}], 'isError': mode == 'error'}
        if mode == 'structured': result = {'structuredContent': value}
        if mode == 'conflict': result['structuredContent'] = dict(value, thoughtNumber=999)
        if mode == 'partial' and count == 2: sys.exit(0)
        if mode == 'rpc-error':
            print(json.dumps({'jsonrpc':'2.0','id':q['id'],'error':{'code':-32603,'message':'failure'}}),flush=True); continue
    else: raise RuntimeError(method)
    print(json.dumps({'jsonrpc':'2.0','id':q['id'],'result':result}),flush=True)
'''
STEPS = [dict(thought='Inspect objective', thoughtNumber=1, totalThoughts=2, nextThoughtNeeded=True),
         dict(thought='Check result', thoughtNumber=2, totalThoughts=2, nextThoughtNeeded=False)]


class SequentialExecutionTests(unittest.TestCase):
    def call(self, mode='ok', steps=STEPS, entry='skill.py', timeout=5, args=None):
        with tempfile.TemporaryDirectory() as td:
            fixture = Path(td)/'fixture.py'; fixture.write_text(SERVER)
            env = dict(os.environ, SEQUENTIAL_THINKING_MCP_COMMAND=json.dumps([sys.executable,str(fixture),mode]))
            if args is None: args = ['--json','--timeout',str(timeout)]
            proc = subprocess.run([sys.executable,str(ROOT/entry),*args], input=json.dumps(steps),capture_output=True,text=True,env=env,timeout=10)
            return proc

    def result(self, **kw):
        proc = self.call(**kw)
        return proc.returncode, json.loads(proc.stdout)

    def test_all_entrypoints_execute_and_keep_session(self):
        for entry in ('skill.py','scripts/run.py','scripts/this_skill.py'):
            with self.subTest(entry=entry):
                code,out = self.result(entry=entry,args=[])
                self.assertEqual(code,0)
                self.assertEqual(out['calls_completed'],2)
                self.assertEqual(out['results'][1]['thoughtHistoryLength'],2)
                self.assertTrue(out['capability_executed'])

    def test_legacy_jsonl(self):
        p = self.call(entry='st_call.py',args=[])
        self.assertEqual(p.returncode,0)
        rows = [json.loads(line) for line in p.stdout.splitlines()]
        self.assertEqual([json.loads(row['result'])['thoughtHistoryLength'] for row in rows],[1,2])

    def test_describe_is_not_execution(self):
        code,out = self.result(mode='hang',args=['--describe'])
        self.assertEqual(code,0); self.assertFalse(out['capability_executed'])
        self.assertEqual(out['status'],'description_only')

    def test_missing_tool_fails(self):
        code,out = self.result(mode='missing'); self.assertNotEqual(code,0); self.assertIn('does not advertise',out['error'])

    def test_tool_error_even_with_plausible_history_fails(self):
        code,out = self.result(mode='error'); self.assertNotEqual(code,0); self.assertFalse(out['capability_executed'])
        self.assertIn('tool error',out['error'])

    def test_rpc_error_fails(self):
        code,out = self.result(mode='rpc-error'); self.assertNotEqual(code,0); self.assertIn('request failed',out['error'])

    def test_history_and_content_mismatch_fail(self):
        for mode in ('mismatch','history','conflict'):
            with self.subTest(mode=mode):
                code,out = self.result(mode=mode); self.assertNotEqual(code,0); self.assertFalse(out['capability_executed'])

    def test_empty_or_invalid_input_never_attempts_execution(self):
        for steps in ([],{},[{'thought':'incomplete'}]):
            code,out = self.result(steps=steps); self.assertNotEqual(code,0); self.assertFalse(out['execution_attempted'])

    def test_partial_result_fails(self):
        code,out = self.result(mode='partial'); self.assertNotEqual(code,0); self.assertTrue(out['partial_execution_possible'])
        self.assertFalse(out['capability_executed'])

    def test_timeout_fails(self):
        code,out = self.result(mode='hang',timeout=0.2); self.assertNotEqual(code,0); self.assertIn('timed out',out['error'])

    def test_wrong_server_fails(self):
        code,out = self.result(mode='wrong-server'); self.assertNotEqual(code,0); self.assertIn('identity/version',out['error'])

    def test_structured_content_revision_branch_and_adjusted_total(self):
        steps = [STEPS[0],dict(STEPS[0],thought='Revise',thoughtNumber=2,totalThoughts=1,isRevision=True,revisesThought=1),
                 dict(STEPS[1],thought='Branch',thoughtNumber=3,totalThoughts=2,branchFromThought=1,branchId='alternate')]
        code,out = self.result(mode='structured',steps=steps)
        self.assertEqual(code,0)
        self.assertEqual([v['thoughtHistoryLength'] for v in out['results']],[1,2,3])
        self.assertEqual(out['results'][-1]['totalThoughts'],3)
        self.assertIn('alternate',out['results'][-1]['branches'])
        self.assertTrue(out['sequence_finished'])


if __name__ == '__main__': unittest.main()
