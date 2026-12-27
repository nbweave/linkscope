"""Real native Windows containment fixtures, never native HTML certification.

On WSL the already available python.exe executes inline code with exact source
paths converted by wslpath. No dependencies or native configuration are added.
The synthetic child uses the production admission/JobProcess implementation.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NATIVE = sys.executable if os.name == "nt" else shutil.which("python.exe")

CHILD = r'''
import importlib.util,sys,json,subprocess,time
spec=importlib.util.spec_from_file_location("fixture_parser_process",sys.argv[1])
backend=importlib.util.module_from_spec(spec);sys.modules[spec.name]=backend;spec.loader.exec_module(backend)
backend.child_admission(int(sys.argv[2]),sys.stdin.buffer,sys.stdout.buffer)
payload=json.loads(sys.stdin.buffer.read().decode("utf-8"))
kind=payload["kind"]
if kind=="memory":
    try:
        block=bytearray(96*1024*1024)
        print("unexpected_allocated",flush=True)
    except MemoryError:
        print("memory_refused",flush=True)
elif kind=="cpu":
    while True: pass
elif kind=="descendant":
    try:
        child=subprocess.Popen([sys.executable,"-I","-B","-c","import time;time.sleep(30)"],
                               stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env={})
        code=child.wait(timeout=2)
        print("descendant_killed" if code else "unexpected_descendant",flush=True)
    except OSError:
        print("descendant_denied",flush=True)
elif kind=="wait":
    time.sleep(30)
else:
    print("payload_received",flush=True)
'''

NATIVE_CASES = r'''
import importlib.util,sys,json,subprocess,time,ctypes,threading
def deny(event,args):
    if event in {"socket.bind","socket.connect","socket.getaddrinfo","socket.gethostbyaddr",
                 "socket.gethostbyname","socket.getnameinfo","socket.sendmsg","socket.sendto"}:
        raise RuntimeError("offline guard")
sys.addaudithook(deny)
source,child_code,marker=sys.argv[1:4]
spec=importlib.util.spec_from_file_location("fixture_parser_process",source)
backend=importlib.util.module_from_spec(spec);sys.modules[spec.name]=backend;spec.loader.exec_module(backend)
jobs=backend.windows_module()
assert sys.platform=="win32"
assert backend.capability()["backend"]=="windows-job"
results=[]
def start(memory=64<<20,cpu=1):
    return backend.spawn([sys.executable,"-I","-B","-c",child_code,source,str(memory)],
                         {"stdin":subprocess.PIPE,"stdout":subprocess.PIPE,"stderr":subprocess.PIPE,"env":{}},
                         backend="windows-job",memory_limit=memory,cpu_seconds=cpu,time_limit=3)
for kind in ("memory","cpu","descendant"):
    owned=start();began=time.monotonic()
    try:
        payload=json.dumps({"kind":kind}).encode()
        if kind=="cpu":
            try: owned.communicate(payload,timeout=10)
            except subprocess.TimeoutExpired: pass
            else: raise AssertionError("CPU loop did not hit watchdog")
            cpu=owned.job.cpu_seconds()
            assert owned.termination_reason=="time" and cpu>=1
            assert time.monotonic()-began<5
            output="cpu_watchdog"
        else:
            out,err=owned.communicate(payload,timeout=3)
            output=out.decode().strip();cpu=owned.job.cpu_seconds()
            assert output=="memory_refused" if kind=="memory" else output in ("descendant_denied","descendant_killed")
        assert owned.finish()
        assert owned.proc.returncode is not None and owned.job.handle is None
        results.append({"case":kind,"output":output,"cpu_seconds":round(cpu,5),
                        "wall_seconds":round(time.monotonic()-began,3),"reaped":True,"zero_active_before_close":True})
    finally:
        assert owned.finish()
# Deliberately permissive test-only Job proves cleanup also kills inherited members.
job=jobs.WindowsJob(128<<20);owned=None;sibling=None
try:
    limits=jobs._query(job.api,job.handle,jobs.EXTENDED_LIMITS,jobs.ExtendedLimits)
    limits.BasicLimitInformation.ActiveProcessLimit=4
    assert job.api.SetInformationJobObject(job.handle,jobs.EXTENDED_LIMITS,ctypes.byref(limits),ctypes.sizeof(limits))
    sibling=subprocess.Popen([sys.executable,"-I","-B","-c","import time;time.sleep(30)"],
                             stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env={})
    code="import sys,subprocess,time;sys.stdin.buffer.read(1);subprocess.Popen([sys.executable,'-I','-B','-c','import time;time.sleep(30)'],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env={});time.sleep(30)"
    proc=subprocess.Popen([sys.executable,"-I","-B","-c",code],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env={})
    owned=backend.JobProcess(proc,job,10)
    # Test-only permissive attachment: production attach rejects active_limit!=1.
    assert job.api.AssignProcessToJobObject(job.handle,proc._handle)
    proc.stdin.write(b"x");proc.stdin.flush()
    until=time.monotonic()+3
    while job.accounting().ActiveProcesses<2 and time.monotonic()<until:time.sleep(.01)
    before=job.accounting().ActiveProcesses;assert before==2
    assert owned.finish() and sibling.poll() is None
    results.append({"case":"permissive_descendant_cleanup","active_before":before,"reaped":True,
                    "zero_active_before_close":True,"unrelated_sibling_survived":True})
finally:
    if owned is not None:assert owned.finish()
    else:job.close()
    if sibling is not None:
        sibling.kill();sibling.wait(timeout=2)
# Exercise real owner closed/other-session and a launch racing close, with actual Job handles.
root=str(__import__("pathlib").Path(source).parents[2]);sys.path.insert(0,root)
from linkscope.pagereads import dom_reading,evidence
prod=evidence._process_backend()
original=prod.spawn
made=[];entered=threading.Event();gate=threading.Event()
def held(argv,arguments,**policy):
    entered.set();assert gate.wait(3)
    owned=original(argv,arguments,**policy);made.append(owned);return owned
prod.spawn=held
first,second=dom_reading.ParserOwner(),dom_reading.ParserOwner()
policy={"backend":"windows-job","memory_limit":64<<20,"cpu_seconds":5,"time_limit":3}
argv=[sys.executable,"-I","-B","-c",child_code,source,str(64<<20)]
kwargs={"stdin":subprocess.PIPE,"stdout":subprocess.PIPE,"stderr":subprocess.PIPE,"env":{},"_parser_policy":policy}
launched=[]
thread=threading.Thread(target=lambda:launched.append(first._spawn(argv,**kwargs)));thread.start()
assert entered.wait(3)
closer=threading.Thread(target=first.close);closer.start();gate.set()
thread.join(5);closer.join(5);assert not thread.is_alive() and not closer.is_alive()
assert made[0].cleanup_confirmed and made[0].poll() is not None
assert first._spawn(argv,**kwargs) is None
prod.spawn=original
other=second._spawn(argv,**kwargs)
assert other.poll() is None
first.close();assert other.poll() is None
second.close();assert other.cleanup_confirmed and other.poll() is not None
results.append({"case":"owner_close_race_and_other_session","race_reaped":True,"closed_launch_refused":True,"other_session_survived":True})
if importlib.util.find_spec("html5lib") is None:
    owner=dom_reading.ParserOwner()
    try:
        owner.run({"document_text":"<html></html>"},3,64<<20)
    except evidence.EvidenceError as error:
        assert "ModuleNotFoundError" in str(error)
    else:raise AssertionError("missing native HTML dependency was not refused")
    assert owner._live==set()
    results.append({"case":"actual_bootstrap_missing_html_dependency","cleaned":True,"html_certified":False})
# Real malformed and late ACKs must withhold the body and close every owned pipe.
for kind in ("bad_ack","expired_ack"):
    __import__("pathlib").Path(marker).unlink(missing_ok=True)
    child="import importlib.util,pathlib,sys,time;spec=importlib.util.spec_from_file_location('ack_fixture',sys.argv[1]);b=importlib.util.module_from_spec(spec);sys.modules[spec.name]=b;spec.loader.exec_module(b);assert sys.stdin.buffer.readline()==b.ADMISSION;b.windows_module().verify_child(64<<20);pathlib.Path(sys.argv[2]).write_text('admission-only');"
    child += "sys.stdout.buffer.write(b'BAD-ACK\\n');" if kind=="bad_ack" else "time.sleep(2);sys.stdout.buffer.write(b.ACK);"
    child += "sys.stdout.buffer.flush();body=sys.stdin.buffer.read();pathlib.Path(sys.argv[2]).write_text('payload-decoded')"
    began=time.monotonic()
    try:
        backend.spawn([sys.executable,"-I","-B","-c",child,source,marker],
                      {"stdin":subprocess.PIPE,"stdout":subprocess.PIPE,"stderr":subprocess.PIPE,"env":{}},
                      backend="windows-job",memory_limit=64<<20,cpu_seconds=2,time_limit=.3)
    except backend.ParserBackendError as error:
        assert error.cleanup_confirmed and error.process is not None
        assert error.process.poll() is not None and error.process.job.handle is None
        assert all(stream is None or stream.closed for stream in (error.process.stdin,error.process.stdout,error.process.stderr))
        assert __import__("pathlib").Path(marker).read_text()=="admission-only"
        assert time.monotonic()-began<2.3
        results.append({"case":kind,"payload_withheld":True,"reaped":True,"pipes_closed":True})
    else:raise AssertionError("invalid ACK admitted")
print(json.dumps({"native_python":sys.version.split()[0],"html5lib_available":importlib.util.find_spec("html5lib") is not None,
                  "results":results}))
'''


def _native_path(path: Path) -> str:
    if os.name == "nt":
        return str(path)
    result = subprocess.run(["wslpath", "-w", str(path)], capture_output=True, text=True, timeout=3, check=True)
    return result.stdout.strip()


@pytest.mark.skipif(NATIVE is None, reason="native Windows Python is not already available")
def test_real_native_windows_memory_cpu_descendants_cleanup_and_owner_race(tmp_path):
    source = _native_path(ROOT / "linkscope" / "pagereads" / "_parser_process.py")
    marker = _native_path(tmp_path / "native-admission-marker.txt")
    completed = subprocess.run([NATIVE, "-I", "-B", "-c", NATIVE_CASES, source, CHILD, marker], capture_output=True,
                               text=True, timeout=30, check=False)
    assert completed.returncode == 0, completed.stderr
    observed = json.loads(completed.stdout)
    cases = [result["case"] for result in observed["results"]]
    assert cases[:5] == ["memory", "cpu", "descendant", "permissive_descendant_cleanup",
                         "owner_close_race_and_other_session"]
    expected_tail = [] if observed["html5lib_available"] else ["actual_bootstrap_missing_html_dependency"]
    assert cases[5:] == [*expected_tail, "bad_ack", "expired_ack"]
    # Dependency presence is reported as observed. Synthetic fixtures certify no native HTML result.
    print(json.dumps(observed, sort_keys=True))
