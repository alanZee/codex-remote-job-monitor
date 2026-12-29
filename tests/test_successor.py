"""模拟 sbatch、squeue、sacct，不连接任何集群。"""
import json
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

script = Path(__file__).resolve().parents[1] / "skills/academic-zero-token-polling-notification/scripts/submit_successor.py"


class SuccessorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        env = patch.dict(os.environ, PATH=str(self.root) + os.pathsep + '/usr/bin:/bin')
        env.start()
        self.addCleanup(env.stop)
        self.tool("sbatch", 'echo "$@" >> calls\ncat > job\necho "857;demo"')
        self.tool("squeue", 'echo 857')
        self.tool("sacct", 'echo 857')
        self.tool("guard", 'test "$2" = 456 && test ! -e "deny-$1"')
        self.tool("run job", 'echo ran >> work')

    def tool(self, name, text):
        path = self.root / name
        path.write_text('#!/bin/sh\n' + text + '\n')
        path.chmod(0o700)

    def invoke(self, *opts):
        return subprocess.run([sys.executable, str(script), '--after', '456', '--minutes', '15',
                               '--gpus', '1', '--guard', 'guard', '--run', 'run job', *opts],
                              cwd=self.root, text=True, capture_output=True, timeout=6)

    def test_dry_run_success_and_idempotence(self):
        p = self.invoke()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse((self.root / 'calls').exists())
        for _ in range(2):
            p = self.invoke('--submit')
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout)['job_id'], '857')
        argv = (self.root / 'calls').read_text().splitlines()
        self.assertEqual(len(argv), 1)
        for option in ('--dependency=afterok:456', '--kill-on-invalid-dep=yes',
                       '--no-requeue', '--time=15', '--gpus=1'):
            self.assertIn(option, argv[0].split())
        subprocess.run(['/bin/sh', 'job'], check=True, cwd=self.root)
        self.assertEqual((self.root / 'work').read_text(), 'ran\n')
        self.assertNotEqual(self.invoke('--submit', '--minutes', '30').returncode, 0)

    def test_denied_before_submission_or_at_start(self):
        flag = self.root / 'deny-submit'
        flag.touch()
        self.assertNotEqual(self.invoke('--submit').returncode, 0)
        self.assertFalse((self.root / 'calls').exists())
        flag.rename(self.root / 'deny-start')
        self.assertEqual(self.invoke('--submit').returncode, 0)
        self.assertNotEqual(subprocess.run(['/bin/sh','job'], cwd=self.root).returncode, 0)
        self.assertFalse((self.root / 'work').exists())

    def test_lost_reply_does_not_resubmit(self):
        self.tool("sbatch", 'echo accepted >> calls\nexit 1')
        for _ in range(2):
            result = self.invoke('--submit')
            self.assertNotEqual(result.returncode, 0)
        self.assertIn('857', result.stderr)
        self.assertEqual((self.root / 'calls').read_text(), 'accepted\n')

    def test_reject_invalid_scope(self):
        for opts in (('--minutes','0'), ('--after','2:3'), ('--run','/bin/true'), ('--gpus','-1')):
            self.assertNotEqual(self.invoke('--submit', *opts).returncode, 0)
        self.assertFalse((self.root / 'calls').exists())
