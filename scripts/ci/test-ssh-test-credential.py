"""No account, credential, daemon or root required to test the policy's routing."""
from pathlib import Path
import os
import runpy
import subprocess
import unittest
from unittest.mock import patch

HERE=Path(__file__).resolve().parent
MOD=runpy.run_path(str(HERE/"ssh-test-credential.py"))
MAIN=MOD["main"]
USER="fixture_user"


class Policy(unittest.TestCase):
    def test_normal_build_opt_in_boundary(self):
        workflow=(HERE.parents[1]/".github/workflows/build-rootfs-and-grub.yml").read_text()
        start=workflow.index("          test_ssh_guard=0\n")
        code=workflow[start:workflow.index("          sensor_deb_dir=", start)]+"\nprintf '%s' \"$test_ssh_guard\""
        for setting,want in ((None,"0"),("","0"),("!","0"),("nonsecret-presence-sentinel","1")):
            env={} if setting is None else {"DEFAULT_USER_PASSWORD_HASH":setting}
            run=subprocess.run(["bash","-eu","-c",code],env=env,text=True,capture_output=True,check=True)
            self.assertEqual((run.stdout,run.stderr),(want,""))
        self.assertIn('env TB321FU_SHARED_TEST_SSH_GUARD="$test_ssh_guard"',workflow)
        self.assertIn("TB321FU_SHARED_TEST_SSH_GUARD=${TB321FU_SHARED_TEST_SSH_GUARD:-0}",(HERE/"build-rootfs-image.sh").read_text())
        self.assertNotIn("TB321FU_SHARED_TEST_SSH_GUARD",(HERE/"apply-workflow-config.sh").read_text())

    def test_unchanged_refused_changed_continues_to_common_auth(self):
        env=dict(PAM_TYPE="auth",PAM_USER=USER,PAM_SERVICE="sshd")
        with patch.dict(os.environ,env,clear=True),patch("os.geteuid",return_value=0):
            for same,status in ((True,1),(False,0)):
                with patch.dict(MAIN.__globals__,state=lambda u:same):
                    self.assertEqual(MAIN(["check",USER]),status)
            for k,v in (("PAM_SERVICE","sudo"),("PAM_TYPE","account"),("PAM_USER","another")):
                with patch.dict(os.environ,{k:v}),self.assertRaises(ValueError):
                    MAIN(["check",USER])

    def test_closed_pam_targets_one_user_and_auth_only(self):
        stanza=MOD["pam_block"](USER).decode().splitlines()
        self.assertEqual(stanza,[f"auth [success=1 default=ignore] pam_succeed_if.so quiet user != {USER}",
            "auth requisite pam_exec.so quiet quiet_log type=auth "+MOD["EXEC"]+" check "+USER])
        self.assertFalse(MOD["guarded"](b"@include common-auth\n",USER))
        self.assertFalse(MOD["guarded"](MOD["pam_block"](USER)+b"@include common-auth\n",USER))


if __name__=="__main__":
    unittest.main()
