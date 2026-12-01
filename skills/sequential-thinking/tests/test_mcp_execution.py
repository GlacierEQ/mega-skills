"""CLI integration tests using an isolated MCP protocol fixture, not a live provider."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SERVER = '''import json, sys, time
mode=sys.argv[1]
count=0
for line in sys.stdin:
    q=json.loads(line); method=q['method']
    if 'id' not in q: continue
    if method=='initialize': result={'serverInfo':{'name':'fixture','version':'1'}}
    elif method=='tools/list': result={'tools':[] if mode=='missing' else [{'name':'sequentialthinking'}]}
    elif method=='tools/call':
        if mode=='hang': time.sleep(30)
        count+=1; s=q['params']['arguments']
        result={'content':[{'type':'text','text':json.dumps({'thoughtNumber':99 if mode=='mismatch' else s['thoughtNumber'],'nextThoughtNeeded':s['nextThoughtNeeded'],'thoughtHistoryLength':count})}],'isError':mode=='error'}
    else: raise RuntimeError(method)
    print(json.dumps({'jsonrpc':'2.0','id':q['id'],'result':result}),flush=True)
'''
STEPS = [dict(thought='Inspect objective', thoughtNumber=1, totalThoughts=2, nextThoughtNeeded=True),
         dict(thought='Check result', thoughtNumber=2, totalThoughts=2, nextThoughtNeeded=False)]

class TestMcpExecution(unittest.TestCase):
    def call(self, mode='ok', steps=STEPS, entry='skill.py', timeout=5):
        with tempfile.TemporaryDirectory() as td:
            fixture=Path(td)/'fixture.py'; fixture.write_text(SERVER)
            env=dict(os.environ, SEQUENTIAL_THINKING_MCP_COMMAND=json.dumps([sys.executable,str(fixture),mode]))
            proc=subprocess.run([sys.executable,str(ROOT/entry),'--json','--timeout',str(timeout)],input=json.dumps(steps),capture_output=True,text=True,env=env,timeout=10)
            return proc.returncode,json.loads(proc.stdout)
    def test_all_entrypoints_execute_and_keep_session(self):
        for entry in ('skill.py','scripts/run.py','scripts/this_skill.py'):
            with self.subTest(entry=entry):
                code,out=self.call(entry=entry)
                self.assertEqual(code,0)
                self.assertEqual(out['calls_completed'],2)
                self.assertEqual(out['results'][1]['thoughtHistoryLength'],2)
                self.assertTrue(out['capability_executed'])
    def test_missing_tool_fails(self):
        code,out=self.call('missing'); self.assertNotEqual(code,0); self.assertIn('does not advertise',out['error'])
    def test_mcp_error_fails(self):
        code,out=self.call('error'); self.assertNotEqual(code,0); self.assertEqual(out['status'],'failed')
    def test_mismatched_result_fails(self):
        code,out=self.call('mismatch'); self.assertNotEqual(code,0); self.assertIn('mismatched',out['error'])
    def test_empty_input_fails(self):
        code,out=self.call(steps=[]); self.assertNotEqual(code,0); self.assertIn('nonempty',out['error'])
    def test_timeout_fails(self):
        code,out=self.call('hang',timeout=0.2); self.assertNotEqual(code,0); self.assertIn('timed out',out['error'])

if __name__=='__main__': unittest.main()
