"""Record SSH directory metadata from the final, unmounted ext4 image. Never read key contents."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess

MARKER=".tb321fu-host-identity-v1"
SHARED_FIELD="shared_test_ssh_guard"
SHARED_SEAL="shared_test_ssh_pam_guard_sealed"
SHARED_RESULT={"on_unchanged_credential":"deny-ssh-password","sealed":True,"public_policy_matches":True,
               "private_state_metadata_valid":True}


def need(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(path):
    val=hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda:stream.read(1<<20),b""):
            val.update(block)
    return val.hexdigest()


def sums(path):
    out={}
    for line in path.read_text("ascii").splitlines():
        match=re.fullmatch(r"([a-f0-9]{64}) [ *]([A-Za-z0-9._+-]+)",line)
        need(match and match[2] not in out,"invalid/duplicate producer checksum record")
        out[match[2]]=match[1]
    return out


def marked(info):
    rows=[s for s in info.splitlines() if s.partition("=")[0]==SHARED_SEAL]
    need(rows in ([],[SHARED_SEAL+"=yes"]),"invalid shared-test SSH seal metadata")
    return bool(rows)


def evidence_shape(data, shared):
    base={"schema","entries","policy","raw_sha256","manifest_sha256","build_info_sha256"}
    need(type(data) is dict and data.keys()==(base|{SHARED_FIELD} if shared else base) and
         data["schema"]==("tb321fu.ssh-image/v2" if shared else "tb321fu.ssh-image/v1"),"SSH schema does not match build profile")
    if shared:
        guard=data[SHARED_FIELD]
        need(type(guard) is dict and guard.keys()==SHARED_RESULT.keys() and
             all(type(guard[k]) is type(v) and guard[k]==v for k,v in SHARED_RESULT.items()),"incorrect shared-test proof")


def shared_test_capture(image, user):
    """Inspect only public policy/code and private-marker *metadata* on final ext4."""
    helper = Path(__file__).with_name("ssh-test-credential.py")
    impl = runpy.run_path(str(helper))
    need(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}", user), "invalid test-profile account")

    def disk(cmd):
        return subprocess.run(["debugfs", "-R", cmd, image], capture_output=True, check=True,
                              env=dict(os.environ, LC_ALL="C")).stdout

    def regular(path, mode, size):
        directory, name=path.rsplit("/", 1)
        # ls -p includes mode (with type), uid/gid and size without reading file data.
        rows=[r.split(b"/") for r in disk("ls -p "+directory).splitlines()]
        hits=[r for r in rows if len(r)==8 and r[5]==name.encode()]
        need(len(hits)==1 and int(hits[0][1])>0 and int(hits[0][2],8)==(0o100000 | mode)
             and hits[0][3:5]==[b"0",b"0"] and int(hits[0][6])==size,
             "shared-test SSH file has wrong identity, metadata or size")

    entries=[r.split(b"/") for r in disk("ls -p /etc").splitlines()]
    state=[r for r in entries if len(r)==8 and r[5]==b"tb321fu-ssh-bootstrap"]
    need(len(state)==1 and int(state[0][1])>0 and int(state[0][2],8)==0o40700 and
         state[0][3:5]==[b"0",b"0"],"private SSH gate directory metadata invalid")
    regular(impl["STATE"]+"/v1", 0o400, 65)
    # The runtime gate refuses a marker with an extra hard link. Read only
    # inode metadata from the sealed image, never the marker's contents.
    links=re.findall(rb"(?m)^Links: +([0-9]+)\b",disk("stat "+impl["STATE"]+"/v1"))
    need(links==[b"1"],"private SSH marker link count differs")
    src=helper.read_bytes()
    regular(impl["EXEC"], 0o755, len(src))
    need(disk("cat "+impl["EXEC"])==src, "final image SSH gate helper changed")
    block=impl["pam_block"](user)
    regular(impl["PAM"], 0o644, 2118 + len(block))
    text=disk("cat "+impl["PAM"])
    need(impl["guarded"](text, user), "final image sshd PAM file changed")
    regular("/etc/ssh/sshd_config", 0o644, 4307)
    need(hashlib.sha256(disk("cat /etc/ssh/sshd_config")).hexdigest()==impl["STOCK_CONFIG"], "final SSH configuration changed")
    entries = [line.split(b"/") for line in disk("ls -p /etc/ssh/sshd_config.d").splitlines() if line]
    need({b".",b".."} <= {e[5] for e in entries if len(e)==8} and
         not any(len(e)!=8 or e[5].endswith(b".conf") for e in entries), "unreviewed SSH drop-in")
    return SHARED_RESULT.copy()


def capture(image,manifest,info,raw):
    # debugfs works read-only by default. ls -p returns inode metadata; unlike
    # a mounted path walk it examines the exact post-e2fsck source of compression.
    run=subprocess.run(["debugfs","-R","ls -p /etc/ssh",image],capture_output=True,check=True,
                       env=dict(os.environ,LC_ALL="C"))
    disk=set()
    for line in run.stdout.decode("ascii").splitlines():
        if not line:
            continue
        row=line.split("/")
        need(len(row)==8 and row[0]==row[-1]=="" and row[1].isdecimal() and int(row[1])>0 and
             re.fullmatch("[0-7]{5,6}",row[2]) and re.fullmatch(r"[a-zA-Z0-9_.+\-]+",row[5]),"invalid ext4 SSH directory entry")
        name=row[5]
        need(name not in disk,"duplicate ext4 SSH entry")
        disk.add(name)
    need({".","..","sshd_config"}<=disk,"cannot read final ext4 SSH directory")
    disk-={".",".."}
    declared=set()
    with manifest.open("rb") as data:
        for line in data:
            cells=line.rstrip(b"\n").split(b"\t",5)
            if len(cells)==6 and cells[5].startswith(b"./etc/ssh/"):
                tail=cells[5][len(b"./etc/ssh/"):]
                if b"/" not in tail:
                    name=tail.decode("ascii")
                    need(name not in declared,"duplicate manifest SSH entry")
                    declared.add(name)
    need(disk==declared and not any(n.startswith(("ssh_host_",".tb321fu-")) for n in disk),
         "SSH namespace not pristine or disagrees with filesystem manifest")
    policy={}
    text=info.read_text();shared=marked(text)
    for line in text.splitlines():
        k,sep,v=line.partition("=")
        if k in ("default_user","ssh_host_identity") or k.startswith("ssh_policy["):
            need(sep and k not in policy and re.fullmatch("[A-Za-z0-9_,.@:+-]{1,256}",v),"invalid SSH policy")
            policy[k]=v
    user=policy.get("default_user")
    fields=("authenticationmethods","passwordauthentication","kbdinteractiveauthentication","pubkeyauthentication","permitrootlogin")
    need(user and set(policy)=={"default_user","ssh_host_identity"} | {"ssh_policy["+u+"]."+f for u in (user,"root") for f in fields},
         "incomplete host identity/authentication metadata")
    need(policy["ssh_host_identity"]=="generated-on-device","wrong SSH identity build marker")
    raw_values=sums(raw)
    need(set(raw_values)=={image.name},"invalid raw ext4 digest inventory")
    data = dict(schema="tb321fu.ssh-image/v1",entries=sorted(disk),policy=policy,
                raw_sha256=raw_values[image.name],build_info_sha256=digest(info),manifest_sha256=digest(manifest))
    if shared:
        data["schema"]="tb321fu.ssh-image/v2"
        data[SHARED_FIELD]=shared_test_capture(image, user)
    evidence_shape(data,shared)
    return data


def bind(evidence,checks,archive_name):
    def unique(pairs):
        out=dict(pairs);need(len(out)==len(pairs),"duplicate SSH evidence key");return out
    data=json.loads(evidence.read_text(),object_pairs_hook=unique)
    values=sums(checks)
    prefix=evidence.name.removesuffix(".ssh-identity.json")
    info=evidence.with_name(prefix+".BUILD-INFO.txt")
    need(info.is_file() and not info.is_symlink() and 0<info.stat().st_size<=128*1024 and
         digest(info)==values.get(info.name),"build profile is not bound to its input")
    evidence_shape(data,marked(info.read_text()))
    need(evidence.name==prefix+".ssh-identity.json" and values.get(evidence.name)==digest(evidence) and
         values.get(prefix+".BUILD-INFO.txt")==data["build_info_sha256"] and
         values.get(prefix+".manifest")==data["manifest_sha256"] and
         re.fullmatch(r"[a-zA-Z0-9._+-]+",archive_name) and archive_name in values,"unbound SSH image evidence")
    data["archive_sha256"]=values[archive_name]
    return data


if __name__=="__main__":
    p=argparse.ArgumentParser()
    sub=p.add_subparsers(dest="mode",required=True)
    c=sub.add_parser("capture")
    for x in ("image","manifest","info","raw"):
        c.add_argument(x,type=Path)
    b=sub.add_parser("bind")
    b.add_argument("evidence",type=Path); b.add_argument("checks",type=Path); b.add_argument("archive_name")
    a=p.parse_args()
    result=capture(a.image,a.manifest,a.info,a.raw) if a.mode=="capture" else bind(a.evidence,a.checks,a.archive_name)
    print(json.dumps(result,separators=(",",":"),sort_keys=True))
