"""Build everything on a stand-in for AWS, use it with the real code, and take it down again.

This answers what a syntax check cannot. Is the table the one our code expects? Is the role we give
a machine enough for its work, and does it stop there? Does destroy leave anything behind that would
go on costing money?

Run it with `make infra`. It needs tofu, and no account.
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import boto3
import pytest
import yaml
from botocore.exceptions import ClientError
from moto import settings
from moto.dynamodb.responses import DynamoHandler
from moto.server import ThreadedMotoServer
from moto.sqs.responses import SQSResponse
from moto.ssm.responses import SimpleSystemManagerResponse

from feedlag import outside
from feedlag.adapters.aws import DynamoLedger, S3Raw, SqsQueue
from feedlag.core.record import taken_down
from feedlag.ports import State, Update

ROOT = Path(__file__).parents[2]
NOW = 4_000_000_000.0  # in 2096: what stays open in here must never be late by the real clock
REFUSED = r"not authorized|AccessDenied|Forbidden"
TRUSTED = "repo:someone@1/feedlag@2:ref:refs/heads/main"
GIVEN = {
    "account_id": "123456789012",
    "alert_email": "someone@example.com",
    "image": "ghcr.io/someone/feedlag@sha256:" + "0123456789" * 6 + "0123",
    "github_subject": TRUSTED,
    "cpu_credits": "standard",  # the stand-in gives this answer, whatever was asked for
}


def table_that_is_meant(self: Any) -> str:
    asked = self.body
    name = asked.get("TableName") or next(iter(asked.get("RequestItems", ["*"])))
    index = f"/index/{asked['IndexName']}" if "IndexName" in asked else ""
    return f"arn:aws:dynamodb:us-east-1:{GIVEN['account_id']}:table/{name}{index}"


def parameter_that_is_meant(self: Any) -> str:
    return f"arn:aws:ssm:us-east-1:{GIVEN['account_id']}:parameter{self._get_param('Name')}"


def right_that_is_meant(self: Any) -> str:
    """There is no right of its own for sending ten messages at once. It is the one for sending."""
    return str(self._get_action()).removesuffix("Batch")


# The stand-in needs addresses like /bucket/key. What it cannot do, it answers with an error, and by
# default that would be tried 25 times. It forgets the labels of buckets and templates, and then a
# second look would always find something. Everything else is used as it is.
ONLY_HERE = """
provider "aws" {
  s3_use_path_style = true
  max_retries       = 2
  default_tags {
    tags = {}
  }
}
"""
NOT_THERE = "-exclude=aws_budgets_budget.month"  # it knows too little about budgets

# Where make keeps the AWS plugin. Without make it would be fetched again each time, 170 MB that
# unpack to 770, and pytest keeps the folders of the last three runs.
PLUGINS = Path(os.environ.get("TF_PLUGIN_CACHE_DIR", Path.home() / ".cache/feedlag/tofu/plugins"))


@dataclass
class Cloud:
    url: str
    folder: Path
    state: dict[str, Any]

    def tofu(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "AWS_ENDPOINT_URL": self.url,
            "AWS_ACCESS_KEY_ID": "local",
            "AWS_SECRET_ACCESS_KEY": "local",
            "TF_DATA_DIR": str(self.folder / "data"),
            "TF_PLUGIN_CACHE_DIR": str(PLUGINS),
            **{f"TF_VAR_{k}": v for k, v in GIVEN.items()},
        }
        return subprocess.run(
            ["tofu", f"-chdir={self.folder / 'infra/aws'}", *args, "-no-color"],
            env=env,
            capture_output=True,
            text=True,
            timeout=170,
        )

    def client(self, service: str, **login: str) -> Any:
        keys = login or {"aws_access_key_id": "local", "aws_secret_access_key": "local"}
        return boto3.client(service, endpoint_url=self.url, region_name="us-east-1", **keys)  # type: ignore[call-overload]

    def everyone_may_do_anything(self, yes: bool) -> None:
        """The stand-in only looks at policies when told to."""
        settings.INITIAL_NO_AUTH_ACTION_COUNT = float("inf" if yes else 0)


@pytest.fixture(scope="module")
def cloud(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Cloud]:
    folder = tmp_path_factory.mktemp("cloud")
    PLUGINS.mkdir(parents=True, exist_ok=True)
    subprocess.run(["bash", str(ROOT / "infra/aws/pack-outside.sh")], check=True)
    for part in ("infra/aws", "k8s", "monitor", "release"):
        shutil.copytree(ROOT / part, folder / part)
    (folder / "infra/aws/only_here_override.tf").write_text(ONLY_HERE)

    with pytest.MonkeyPatch.context() as patch:
        # A right to one table is a right to that table only. The stand-in checks this for buckets,
        # queues and roles. For the other two it has a hook, but nothing in it.
        for service, hook, meant in (
            (DynamoHandler, "_determine_resource", table_that_is_meant),
            (SimpleSystemManagerResponse, "_determine_resource", parameter_that_is_meant),
            (SQSResponse, "_get_iam_action", right_that_is_meant),
        ):
            patch.setattr(service, hook, meant, raising=False)
        # AWS's ready-made policies are there as well. Whoever attaches one finds out what is in it.
        patch.setenv("MOTO_IAM_LOAD_MANAGED_POLICIES", "true")
        server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
        server.start()
        _, port = server.get_host_and_port()
        # By name and not by number: some requests go to <account>.localhost.
        cloud = Cloud(f"http://localhost:{port}", folder, {})
        for step in (["init"], ["apply", "-auto-approve", NOT_THERE]):
            done = cloud.tofu(*step)
            assert done.returncode == 0, done.stdout + done.stderr
        cloud.state = {
            k: v["value"] for k, v in json.loads(cloud.tofu("output", "-json").stdout).items()
        }
        yield cloud
        server.stop()


@pytest.fixture
def role(cloud: Cloud) -> Iterator[Callable[[str], Callable[[str], Any]]]:
    """Borrow a role, and from then on let the stand-in enforce what it may do."""

    def borrow(name: str) -> Callable[[str], Any]:
        cloud.everyone_may_do_anything(True)
        arn = f"arn:aws:iam::{GIVEN['account_id']}:role/feedlag-{name}"
        got = cloud.client("sts").assume_role(RoleArn=arn, RoleSessionName="test")["Credentials"]
        cloud.everyone_may_do_anything(False)
        return lambda service: cloud.client(
            service,
            aws_access_key_id=got["AccessKeyId"],
            aws_secret_access_key=got["SecretAccessKey"],
            aws_session_token=got["SessionToken"],
        )

    yield borrow
    cloud.everyone_may_do_anything(True)


def test_our_code_works_on_it_with_a_workers_role(cloud: Cloud, role: Any) -> None:
    client = role("worker")
    names = cloud.state["settings"]
    queue = SqsQueue(client("sqs"), names["FEEDLAG_QUEUE_URL"], listen=0)
    ledger = DynamoLedger(client("dynamodb"), names["FEEDLAG_TABLE"])
    raw = S3Raw(client("s3"), names["FEEDLAG_BUCKET"])

    first, second = (Update(p, 5, n, False, NOW + n) for n, p in enumerate(["left-pad", "@a/b"]))
    raw.keep_page([first, second])
    queue.put([first, second], 0)
    for update in (first, second):
        assert ledger.announce(update, NOW)
    assert [e.update for e in ledger.oldest(State.OPEN, 10)] == [first, second]  # by the index

    jobs = {job.update.package: job for job in queue.take(10)}
    assert jobs.keys() == {"left-pad", "@a/b"}
    ledger.start(first, "worker-1", NOW)
    raw.keep_record(first, taken_down("left-pad", 5, int(NOW)))
    assert ledger.settle(first, State.RECORDED, NOW, got_rev=5)
    queue.done(jobs["left-pad"])
    queue.later(jobs["@a/b"], 60)

    assert queue.counts().held == 1
    assert ledger.known([first, second]) == {("left-pad", 5), ("@a/b", 5)}
    assert list(raw.pages()) == [[first, second]]


def test_finished_lines_are_forgotten_after_a_while(cloud: Cloud) -> None:
    """Our code writes `forget_at`. If the table does not know that word, it only ever grows."""
    table = cloud.state["settings"]["FEEDLAG_TABLE"]
    said = cloud.client("dynamodb").describe_time_to_live(TableName=table)
    assert said["TimeToLiveDescription"] == {
        "TimeToLiveStatus": "ENABLED",
        "AttributeName": "forget_at",
    }


def test_a_worker_reads_what_it_needs_to_start_and_no_other_secret(cloud: Cloud, role: Any) -> None:
    """AWS's ready-made policy for a shell would let it read all of them."""
    everything, secrets = (
        cloud.client("ssm"),
        ["join-word", "image-token", "mongo-uri", "people-key"],
    )
    for name in secrets:
        everything.put_parameter(Name=f"/feedlag/{name}", Value="x", Type="SecureString")

    def read(who: str) -> list[str]:
        ssm, got = role(who)("ssm"), []
        for name in secrets:
            try:
                ssm.get_parameter(Name=f"/feedlag/{name}", WithDecryption=True)
                got.append(name)
            except ClientError as error:
                if not re.search(REFUSED, str(error)):
                    raise
        return got

    assert read("worker") == ["join-word", "image-token"]
    assert read("main") == secrets


def test_a_workers_role_stops_there(cloud: Cloud, role: Any) -> None:
    client, names = role("worker"), cloud.state["settings"]
    forbidden: list[Callable[[], Any]] = [
        lambda: client("dynamodb").scan(TableName="another-table"),
        lambda: client("dynamodb").delete_table(TableName=names["FEEDLAG_TABLE"]),
        lambda: client("s3").delete_bucket(Bucket=names["FEEDLAG_BUCKET"]),
        lambda: client("sqs").purge_queue(QueueUrl=names["FEEDLAG_QUEUE_URL"]),
        lambda: client("ssm").put_parameter(Name="/feedlag/join-word", Value="x", Type="String"),
        lambda: client("iam").list_roles(),
        lambda: client("ec2").describe_instances(),
    ]
    for attempt in forbidden:
        with pytest.raises(ClientError, match=REFUSED):
            attempt()


def test_the_look_from_outside(cloud: Cloud, role: Any, monkeypatch: Any, capsys: Any) -> None:
    """With the settings and the rights that AWS will give it."""
    made = cloud.client("lambda").get_function_configuration(FunctionName="feedlag-outside")
    alarms = cloud.client("cloudwatch").describe_alarms()["MetricAlarms"]
    names, now = made["Environment"]["Variables"], time.time()
    lines = [Update(p, 5, n, False, now - 900) for n, p in enumerate(["kept", "forgotten"])]
    DynamoLedger(cloud.client("dynamodb"), names["FEEDLAG_TABLE"]).announce(lines[0], now - 120)
    S3Raw(cloud.client("s3"), names["FEEDLAG_BUCKET"]).keep_page(lines)

    client = role("outside")
    monkeypatch.setattr(outside, "boto3", SimpleNamespace(client=client))
    names["AWS_LAMBDA_FUNCTION_NAME"] = made["FunctionName"]
    monkeypatch.setattr(outside, "os", SimpleNamespace(environ=names))
    outside.handler({}, None)
    said = json.loads(capsys.readouterr().out)
    assert said["LinesWithoutEntry"] == 1
    assert 2 <= said["MinutesOverdue"] < 3
    assert 0 <= said["_aws"]["Timestamp"] - int(now * 1000) < 60_000
    [group] = said["_aws"]["CloudWatchMetrics"]
    assert all(a["AlarmActions"] and a["EvaluationPeriods"] > 1 for a in alarms)
    assert "breaching" in {a["TreatMissingData"] for a in alarms}  # or silence would be fine
    told = {(group["Namespace"], m["Name"], str(group["Dimensions"])) for m in group["Metrics"]}
    assert told == {(a["Namespace"], a["MetricName"], str([a["Dimensions"]])) for a in alarms}

    ledger = DynamoLedger(client("dynamodb"), names["FEEDLAG_TABLE"])
    raw = S3Raw(client("s3"), names["FEEDLAG_BUCKET"])
    forbidden: list[Callable[[], Any]] = [
        lambda: ledger.announce(lines[1], now),
        lambda: raw.keep_page(lines),
        lambda: client("s3").get_object(Bucket=raw.bucket, Key="records/kept/00000005.json.gz"),
        lambda: client("s3").list_objects_v2(Bucket="another-bucket"),
        lambda: client("ssm").get_parameter(Name="/feedlag/mongo-uri"),
    ]
    for attempt in forbidden:
        with pytest.raises(ClientError, match=REFUSED):
            attempt()


def test_the_packed_look_has_all_it_needs(cloud: Cloud) -> None:
    """Except boto3, which AWS adds, and orjson, which is there but for another processor."""
    code = """if True:
        import orjson, sys; sys.path.insert(0, "build/outside.zip")
        import feedlag.outside as a, prometheus_client as b
        assert a.__file__[:5] == b.__file__[:5] == "build" and "pymongo" not in sys.modules"""
    subprocess.run([sys.executable, "-I", "-c", code], cwd=cloud.folder / "infra/aws", check=True)


def test_only_what_runs_on_main_can_borrow_the_release_role(cloud: Cloud) -> None:
    said = cloud.client("iam").get_role(RoleName="feedlag-release")["Role"]
    [rule] = said["AssumeRolePolicyDocument"]["Statement"]
    assert rule["Condition"] == {
        "StringEquals": {
            "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
            "token.actions.githubusercontent.com:sub": TRUSTED,
        }
    }


def test_the_release_role_can_ask_for_one_thing(cloud: Cloud) -> None:
    said = cloud.client("iam").get_role_policy(
        RoleName="feedlag-release", PolicyName="roll-and-nothing-else"
    )["PolicyDocument"]["Statement"]
    assert [s["Action"] for s in said] == ["ssm:SendCommand", "ssm:GetCommandInvocation"]
    assert sorted(r.split(":", 5)[5] for r in said[0]["Resource"]) == [
        "document/feedlag-roll",
        f"instance/{cloud.state['main_machine']}",
    ]


def test_what_a_release_may_say(cloud: Cloud) -> None:
    """A version by its fingerprint and the names of alarms. Nothing a shell could take for more."""
    document = cloud.client("ssm").get_document(Name="feedlag-roll")
    asked = json.loads(document["Content"])["parameters"]
    fine = {"image": f"ghcr.io/someone/feedlag@sha256:{'a' * 64}", "despite": "WorkersFail NotRead"}
    assert asked.keys() == fine.keys()
    assert re.search(asked["despite"]["allowedPattern"], asked["despite"]["default"])
    for name, value in fine.items():
        assert re.search(asked[name]["allowedPattern"], value)
        for more in ("'; id #", "$(id)", "`id`", "\nid"):
            assert not re.search(asked[name]["allowedPattern"], value + more)


def on_the_machine(cloud: Cloud, folder: Path, despite: str, flock: str = "") -> tuple[int, str]:
    """The commands of a release as the machine gets them, run for real. How did it end, and what
    was roll.py given? Only the programs they call are ours, and two folders.
    """
    document = json.loads(cloud.client("ssm").get_document(Name="feedlag-roll")["Content"])
    [step] = document["mainSteps"]
    script = "\n".join(step["inputs"]["runCommand"])
    despite = despite or document["parameters"]["despite"]["default"]  # as GitHub leaves it out
    for blank, value in {"despite": despite, "image": GIVEN["image"]}.items():
        script = script.replace("{{ " + blank + " }}", value)
    for place in ("/usr/local/bin", "/run"):
        script = script.replace(place, str(folder))
    said = folder / "said"
    said.touch()
    programs = {
        "flock": flock,
        "kubectl": "echo 10.43.0.9",
        "python3": f"""printf '%s|' "$@" > {said}""",
    }
    for name, does in programs.items():
        (folder / name).write_text(f"#!/bin/bash\n{does}\n")
        (folder / name).chmod(0o755)
    return subprocess.run(["sh", "-c", script]).returncode, said.read_text()


@pytest.mark.parametrize("despite", ["", "WorkersFail UpdatesOverdue"])
def test_the_machine_passes_on_what_it_was_told(cloud: Cloud, tmp_path: Path, despite: str) -> None:
    """Without the quotes, no name at all would take the image for one, on every release."""
    ours = "/opt/feedlag/release/roll.py|--prometheus|http://10.43.0.9:9090|--despite"
    assert on_the_machine(cloud, tmp_path, despite) == (0, f"{ours}|{despite}|{GIVEN['image']}|")


def test_a_second_release_has_to_wait(cloud: Cloud, tmp_path: Path) -> None:
    """It would take the first for one that never finished, and put everything back."""
    assert on_the_machine(cloud, tmp_path, "", flock="exit 1") == (1, "")


def start_scripts(cloud: Cloud) -> dict[str, str]:
    ec2 = cloud.client("ec2")
    main = ec2.describe_instance_attribute(
        InstanceId=cloud.state["main_machine"], Attribute="userData"
    )["UserData"]["Value"]
    [version] = ec2.describe_launch_template_versions(
        LaunchTemplateName="feedlag-worker", Versions=["$Latest"]
    )["LaunchTemplateVersions"]
    packed = {"main": main, "worker": version["LaunchTemplateData"]["UserData"]}
    for name, body in packed.items():
        assert len(base64.b64decode(body)) < 16_384, f"{name}: AWS takes no longer one"
    return {n: gzip.decompress(base64.b64decode(body)).decode() for n, body in packed.items()}


def test_the_start_scripts_are_sound(cloud: Cloud, tmp_path: Path) -> None:
    """As the machines get them, with every blank filled in."""
    for name, text in start_scripts(cloud).items():
        own = re.sub(r"<<'END_OF_FILE'.*?\nEND_OF_FILE\n", "", text, flags=re.DOTALL)
        assert "${" not in own, f"{name}: something was left blank"
        script = tmp_path / f"{name}.sh"
        script.write_text(text)
        done = subprocess.run(["shellcheck", str(script)], capture_output=True, text=True)
        assert done.returncode == 0, done.stdout


def test_every_file_arrives_in_one_piece(cloud: Cloud) -> None:
    text = start_scripts(cloud)["main"]
    sent = re.findall(
        r"""cat > "/opt/feedlag/(\S+)" <<'END_OF_FILE'\n(.*?\n)END_OF_FILE\n""", text, re.DOTALL
    )
    files = {path: body for path, body in sent if path != "forget-machines.sh"}
    assert files == {path: (ROOT / path).read_text() for path in files}
    needed = {"release/roll.py", "k8s/put.sh", "k8s/worker.yaml", "monitor/alarms.yml"}
    assert needed <= files.keys()


@dataclass
class Machine:
    """Runs the first half of a start script in a folder, up to where k3s would begin."""

    text: str
    folder: Path
    refusals: int = 0  # how often AWS says no before the rights of this machine have arrived

    def __post_init__(self) -> None:
        self.store = self.folder / "store"  # what is in the parameter store, one file for each
        self.store.mkdir(exist_ok=True)
        self.left = self.folder / "refusals"
        self.left.write_text("no\n" * self.refusals)
        self.restarts = self.folder / "restarts"  # of AWS's agent: how many refusals were left then
        (self.folder / "systemctl").write_text(
            f'#!/bin/bash\ngrep -c no "{self.left}" >> "{self.restarts}"\n'
        )
        (self.folder / "systemctl").chmod(0o755)
        (self.folder / "aws").write_text(
            f"""#!/bin/bash
if [ -s "{self.left}" ]; then
  sed -i.old 1d "{self.left}"
  echo "An error occurred (AccessDeniedException)" >&2
  exit 254
fi
file="{self.store}/$(basename "$4")"
if [ "$2" = get-parameter ]; then
  cat "$file" 2> /dev/null || {{ echo "An error occurred (ParameterNotFound)" >&2; exit 254; }}
  exit
fi
value="${{!#}}"
cp "${{value#file://}}" "$file"
"""
        )
        (self.folder / "aws").chmod(0o755)

    def start(self, name: str) -> Path:
        home = self.folder / name
        begin, end = self.text.index("secret() {"), self.text.index("cat > /etc/systemd/system/k3s")
        part = (
            self.text[begin:end].replace("/etc/", f"{home}/etc/").replace("/opt/", f"{home}/opt/")
        )
        (home / "etc").mkdir(parents=True)
        (home / "part.sh").write_text("set -euo pipefail\nln() { :; }\nsleep() { :; }\n" + part)
        env = {**os.environ, "PATH": f"{self.folder}:{os.environ['PATH']}"}
        done = subprocess.run(
            ["bash", str(home / "part.sh")], env=env, capture_output=True, text=True
        )
        assert done.returncode == 0, done.stderr
        (home / "said").write_text(done.stdout + done.stderr)
        return home


def test_a_new_main_machine_keeps_the_word_for_joining(cloud: Cloud, tmp_path: Path) -> None:
    """Workers that start at the same moment may have read it already."""
    machine = Machine(start_scripts(cloud)["main"], tmp_path)
    word = (machine.start("first") / "etc/feedlag/join-word").read_text().strip()
    assert len(word) > 30
    assert (machine.start("second") / "etc/feedlag/join-word").read_text().strip() == word


@pytest.mark.parametrize("kind", ["main", "worker"])
def test_the_key_to_our_image_ends_up_in_one_place(cloud: Cloud, tmp_path: Path, kind: str) -> None:
    machine = Machine(start_scripts(cloud)[kind], tmp_path)
    (machine.store / "join-word").write_text("word")
    assert not (machine.start("public") / "etc/rancher/k3s/registries.yaml").exists()

    (machine.store / "image-token").write_text("ghp_not_a_real_one\n")
    home = machine.start("private")
    file = home / "etc/rancher/k3s/registries.yaml"
    login = {"username": "someone", "password": "ghp_not_a_real_one"}
    assert yaml.safe_load(file.read_text()) == {"configs": {"ghcr.io": {"auth": login}}}
    assert file.stat().st_mode & 0o777 == 0o600
    assert "ghp_" not in (home / "said").read_text()  # what it says ends up in a log


def test_a_machine_that_is_ahead_of_its_rights_waits(cloud: Cloud, tmp_path: Path) -> None:
    """A refusal does not mean that there is no key. And AWS's agent is woken once it is over."""
    machine = Machine(start_scripts(cloud)["worker"], tmp_path, refusals=3)
    (machine.store / "join-word").write_text("word")
    (machine.store / "image-token").write_text("ghp_not_a_real_one\n")
    home = machine.start("early")
    assert "ghp_not_a_real_one" in (home / "etc/rancher/k3s/registries.yaml").read_text()
    assert machine.restarts.read_text() == "0\n"


def test_a_machine_is_taken_off_the_list_when_it_was_silent_twice(tmp_path: Path) -> None:
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(
        """#!/bin/bash
if [ "$1" = get ]; then cat nodes; else echo "$@" >> asked; fi
"""
    )
    kubectl.chmod(0o755)

    def look(*nodes: str) -> str:
        (tmp_path / "nodes").write_text("".join(f"{n}   <none>   5d   v1.37.4\n" for n in nodes))
        (tmp_path / "asked").write_text("")
        subprocess.run(
            ["bash", str(ROOT / "infra/aws/forget-machines.sh"), "last"],
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
            cwd=tmp_path,
            check=True,
        )
        return (tmp_path / "asked").read_text()

    assert look("a   Ready", "b   NotReady") == ""
    assert look("a   NotReady", "b   NotReady,SchedulingDisabled", "c   Ready") == "delete node b\n"
    assert look("a   Ready", "c   NotReady") == ""  # a came back in time
    assert look("a   Ready", "c   Ready") == ""


def test_a_second_look_finds_nothing_to_change(cloud: Cloud) -> None:
    done = cloud.tofu("plan", "-detailed-exitcode", NOT_THERE)
    assert done.returncode == 0, done.stdout + done.stderr


def test_destroy_leaves_nothing_behind(cloud: Cloud) -> None:
    """Last, because it takes everything down. The bucket still has files in it by now."""
    done = cloud.tofu("destroy", "-auto-approve")
    assert done.returncode == 0, done.stdout + done.stderr
    ec2, iam = cloud.client("ec2"), cloud.client("iam")
    running = [
        i["InstanceId"]
        for r in ec2.describe_instances()["Reservations"]
        for i in r["Instances"]
        if i["State"]["Name"] not in ("terminated", "shutting-down")
    ]
    left = {
        "buckets": cloud.client("s3").list_buckets()["Buckets"],
        "tables": cloud.client("dynamodb").list_tables()["TableNames"],
        "queues": cloud.client("sqs").list_queues().get("QueueUrls", []),
        "machines": running,
        "disks": ec2.describe_volumes(Filters=[{"Name": "status", "Values": ["available"]}])[
            "Volumes"
        ],
        "templates": ec2.describe_launch_templates()["LaunchTemplates"],
        "groups": cloud.client("autoscaling").describe_auto_scaling_groups()["AutoScalingGroups"],
        "roles": [r["RoleName"] for r in iam.list_roles()["Roles"] if "feedlag" in r["RoleName"]],
        "functions": cloud.client("lambda").list_functions()["Functions"],
        "alarms": cloud.client("cloudwatch").describe_alarms()["MetricAlarms"],
        "clocks": cloud.client("scheduler").list_schedules()["Schedules"],
        "topics": cloud.client("sns").list_topics()["Topics"],
        "logs": cloud.client("logs").describe_log_groups()["logGroups"],
        "logins": iam.list_open_id_connect_providers()["OpenIDConnectProviderList"],
    }
    assert left == {name: [] for name in left}
