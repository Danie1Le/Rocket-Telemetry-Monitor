import json
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
import redis
import yaml
from boto3.dynamodb.types import TypeDeserializer
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from processor import __main__ as proc
from processor import alerts, readings

REPO = Path(__file__).resolve().parents[2]
ELASTICMQ_CONF = REPO / "local" / "elasticmq.conf"
VALKEY_MANIFEST = REPO / "k8s" / "base" / "valkey.yaml"


@pytest.fixture(autouse=True)
def _new_loop(monkeypatch):
    """Each test's poll loop has just started."""
    monkeypatch.setattr(proc, "watched", None)


def _endpoint(container: DockerContainer, port: int) -> str:
    return (
        f"http://{container.get_container_host_ip()}:{container.get_exposed_port(port)}"
    )


@pytest.fixture(scope="session")
def aws_env():
    env = pytest.MonkeyPatch()
    env.setenv("AWS_DEFAULT_REGION", "us-east-2")
    env.setenv("AWS_ACCESS_KEY_ID", "local")
    env.setenv("AWS_SECRET_ACCESS_KEY", "local")
    yield env
    env.undo()


class FakeDynamo:
    """Answers the real client's BatchWriteItem from memory. Like DynamoDB, it refuses the
    whole call for more than 25 items, a key twice or one item it cannot take.

    A test may replace `refuses(item)`, and `takes(items)`: how many items of this call
    there is capacity for. The rest are returned as unprocessed, or with none taken the
    call is throttled."""

    def __init__(self):
        self.items, self.calls = {}, []
        self.refuses = lambda item: False
        self.takes = len

    def answer(self, params, **kwargs):
        [(table, puts)] = json.loads(params["body"])["RequestItems"].items()
        items = [
            {
                k: TypeDeserializer().deserialize(v)
                for k, v in p["PutRequest"]["Item"].items()
            }
            for p in puts
        ]
        keys = [(i["flightSensor"], int(i["second"])) for i in items]
        self.calls.append(keys)
        if len(keys) > 25 or len({*keys}) < len(keys) or any(map(self.refuses, items)):
            return self._error("ValidationException")
        taken = self.takes(items)
        if not taken:
            return self._error("ProvisionedThroughputExceededException")
        self.items.update(zip(keys[:taken], items[:taken], strict=True))
        left = {table: puts[taken:]} if taken < len(puts) else {}
        return SimpleNamespace(status_code=200), {"UnprocessedItems": left}

    @staticmethod
    def _error(code):
        error = {"Code": code, "Message": "from FakeDynamo"}
        return SimpleNamespace(status_code=400), {"Error": error}


@pytest.fixture
def dynamo(monkeypatch):
    """The `readings` table in memory: no Docker, no network."""
    fake = FakeDynamo()
    table = boto3.resource(
        "dynamodb",
        region_name="us-east-2",
        aws_access_key_id="local",
        aws_secret_access_key="local",
    ).Table("readings")
    table.meta.client.meta.events.register(
        "before-call.dynamodb.BatchWriteItem", fake.answer
    )
    monkeypatch.setattr(readings, "_table", lambda: table)
    return fake


def _create_table(name: str, hash_key: tuple, range_key: tuple):
    # Same keys as local/init.sh.
    boto3.client("dynamodb").create_table(
        TableName=name,
        AttributeDefinitions=[
            {"AttributeName": n, "AttributeType": t} for n, t in (hash_key, range_key)
        ],
        KeySchema=[
            {"AttributeName": hash_key[0], "KeyType": "HASH"},
            {"AttributeName": range_key[0], "KeyType": "RANGE"},
        ],
        ProvisionedThroughput={"ReadCapacityUnits": 20, "WriteCapacityUnits": 20},
    )


def _empty(table, *keys: str) -> None:
    with table.batch_writer() as batch:
        for item in table.scan()["Items"]:
            batch.delete_item(Key={k: item[k] for k in keys})


@pytest.fixture(scope="session")
def _dynamodb(aws_env):
    # Same image as docker-compose.yml.
    with (
        DockerContainer("amazon/dynamodb-local:2.5.4")
        .with_exposed_ports(8000)
        .with_command("-jar DynamoDBLocal.jar -inMemory")
        .waiting_for(LogMessageWaitStrategy("Initializing DynamoDB Local")) as container
    ):
        aws_env.setenv("AWS_ENDPOINT_URL_DYNAMODB", _endpoint(container, 8000))
        yield


@pytest.fixture(scope="session")
def _readings_table(_dynamodb, aws_env):
    aws_env.setenv("READINGS_TABLE", "readings")
    readings._table.cache_clear()
    _create_table("readings", ("flightSensor", "S"), ("second", "N"))
    yield readings._table()
    readings._table.cache_clear()


@pytest.fixture
def table(_readings_table):
    """The `readings` table, emptied after each test."""
    yield _readings_table
    _empty(_readings_table, "flightSensor", "second")


@pytest.fixture(scope="session")
def _alerts_table(_dynamodb, aws_env):
    aws_env.setenv("ALERTS_TABLE", "alerts")
    alerts._table.cache_clear()
    _create_table("alerts", ("flightId", "S"), ("alertKey", "S"))
    yield alerts._table()
    alerts._table.cache_clear()


@pytest.fixture(scope="session")
def _valkey(aws_env):
    # The image and arguments the cluster runs.
    deployment = next(yaml.safe_load_all(VALKEY_MANIFEST.read_text()))
    spec = deployment["spec"]["template"]["spec"]["containers"][0]
    with (
        DockerContainer(spec["image"])
        .with_command(spec["args"])
        .with_exposed_ports(6379)
        .waiting_for(LogMessageWaitStrategy("Ready to accept connections")) as container
    ):
        host, port = container.get_container_host_ip(), container.get_exposed_port(6379)
        aws_env.setenv("VALKEY_URL", f"redis://{host}:{port}")
        alerts._valkey.cache_clear()
        yield alerts._valkey()
        alerts._valkey.cache_clear()


@pytest.fixture
def alerts_table(_alerts_table, _valkey):
    """The `alerts` table and Valkey, both emptied after each test."""
    yield _alerts_table
    _valkey.flushdb()
    _empty(_alerts_table, "flightId", "alertKey")


@pytest.fixture(scope="session")
def _elasticmq(aws_env):
    # Same image and queue config (redrive to the DLQ after 3 receives) as docker-compose.yml.
    with (
        DockerContainer("softwaremill/elasticmq-native:1.6.11")
        .with_exposed_ports(9324)
        .with_volume_mapping(str(ELASTICMQ_CONF), "/opt/elasticmq.conf", "ro")
        .waiting_for(LogMessageWaitStrategy("started")) as container
    ):
        aws_env.setenv("AWS_ENDPOINT_URL_SQS", _endpoint(container, 9324))
        sqs = boto3.client("sqs")
        url = sqs.get_queue_url(QueueName="telemetry-readings")["QueueUrl"]
        dlq = sqs.get_queue_url(QueueName="telemetry-readings-dlq")["QueueUrl"]
        # 1s instead of 30s, so redelivery tests run in seconds.
        sqs.set_queue_attributes(QueueUrl=url, Attributes={"VisibilityTimeout": "1"})
        yield SimpleNamespace(sqs=sqs, url=url, dlq=dlq)


@pytest.fixture(scope="session")
def _moto(aws_env):
    # Same image as docker-compose.yml. One SQS queue subscribed to the topic is the inbox.
    with (
        DockerContainer("motoserver/moto:5.0.28")
        .with_exposed_ports(5000)
        .waiting_for(LogMessageWaitStrategy("Running on")) as container
    ):
        endpoint = _endpoint(container, 5000)
        aws_env.setenv("AWS_ENDPOINT_URL_SNS", endpoint)
        alerts._sns.cache_clear()
        sns = boto3.client("sns", endpoint_url=endpoint)
        sqs = boto3.client("sqs", endpoint_url=endpoint)
        topic = sns.create_topic(Name="alerts")["TopicArn"]
        aws_env.setenv("ALERTS_TOPIC_ARN", topic)
        url = sqs.create_queue(QueueName="inbox")["QueueUrl"]
        arn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])[
            "Attributes"
        ]["QueueArn"]
        sns.subscribe(
            TopicArn=topic,
            Protocol="sqs",
            Endpoint=arn,
            Attributes={"RawMessageDelivery": "true"},
        )
        yield SimpleNamespace(sqs=sqs, url=url)
        alerts._sns.cache_clear()


@pytest.fixture
def emails(_moto):
    """Callable returning the bodies of the emails published since the last call."""

    def drain() -> list[str]:
        bodies = []
        while messages := _moto.sqs.receive_message(
            QueueUrl=_moto.url, MaxNumberOfMessages=10
        ).get("Messages"):
            for m in messages:
                bodies.append(m["Body"])
                _moto.sqs.delete_message(
                    QueueUrl=_moto.url, ReceiptHandle=m["ReceiptHandle"]
                )
        return bodies

    drain()
    yield drain
    drain()


@pytest.fixture
def clock(monkeypatch):
    """The processor's clock, `ahead` seconds from the real one: a minute after the tests'
    flights start, because a batch hours old is not checked by the rules."""
    real = time.time
    clock = SimpleNamespace(ahead=1794233041 + 60 - real())
    monkeypatch.setattr(time, "time", lambda: real() + clock.ahead)
    return clock


@pytest.fixture
def queues(_elasticmq, alerts_table, emails, clock):
    """The queue and its DLQ, purged after each test. The loop also needs alerts_table,
    a topic for the alert emails and the time of the flights."""
    yield _elasticmq
    for url in (_elasticmq.url, _elasticmq.dlq):
        _elasticmq.sqs.purge_queue(QueueUrl=url)


class Crash(BaseException):
    """The process dies here: no `except Exception` runs."""


class NetworkCalls(Counter):
    """Calls by name. Once there are `crash_after` of them, every further one fails unsent,
    as if the process had died: what its cleanup would send does not arrive either."""

    crash_after = None

    def count(self, name):
        if self.total() == self.crash_after:
            raise Crash
        self[name] += 1


@pytest.fixture
def network_calls(queues, table, monkeypatch):
    """Counts what really leaves the process, by name: every SQS and DynamoDB request as
    botocore sends it (`sqs.ReceiveMessage`), a retry included, and every packet to Valkey
    (`valkey`), where a pipeline is one."""
    calls = NetworkCalls()

    def count_request(event_name, **kwargs):
        calls.count(event_name.removeprefix("before-send."))

    clients = [queues.sqs, readings._table().meta.client, alerts._table().meta.client]
    for client in clients:
        client.meta.events.register("before-send", count_request)

    alerts._valkey().ping()  # connect first, so the handshake is not counted
    real_send = redis.connection.AbstractConnection.send_packed_command

    def count_packet(*args, **kwargs):
        calls.count("valkey")
        return real_send(*args, **kwargs)

    monkeypatch.setattr(
        redis.connection.AbstractConnection, "send_packed_command", count_packet
    )
    yield calls
    for client in clients:
        client.meta.events.unregister("before-send", count_request)
