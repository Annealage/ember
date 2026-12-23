import json
import logging
import os
import threading
from importlib.resources import files

from jsonschema import Draft202012Validator

from annealage_ember import jsonlog


def test_schema_accepts_producer_and_collector_events():
    schema = json.loads(files("annealage_ember").joinpath("jsonlog.schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    read_fd, write_fd = os.pipe()
    output = bytearray()

    def drain():
        while chunk := os.read(read_fd, 65536):
            output.extend(chunk)

    reader = threading.Thread(target=drain)
    reader.start()
    handler = jsonlog.JsonHandler(write_fd, service="trace", component="review", environment="test")
    logger = logging.getLogger("schema-test")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        logger.info("Authorization: Bearer abcdefghijkl", extra={"job_id": "job_test"})
        logger.info("invalid %d", "not a number")
        handler.close()
    finally:
        logger.removeHandler(handler)
        os.close(write_fd)
        reader.join(timeout=5)
        os.close(read_fd)

    events = [json.loads(line) for line in output.splitlines()]
    assert {event.get("error_code") for event in events} >= {"log_redacted", "log_format_failed"}
    assert any(event.get("job_id") == "job_test" for event in events)
    for event in events:
        validator.validate(event)

    collector = jsonlog.StreamRedactor(service="hosted", environment="test")
    collector_events = collector.feed(b"not-json\n")
    assert json.loads(collector_events[0])["error_code"] == "log_rejected"
    collector_events += collector.feed(
        json.dumps({**events[0], "message": "Authorization: Bearer abcdefghijkl"}).encode() + b"\n"
    )
    assert any(json.loads(line).get("error_code") == "log_redacted" for line in collector_events)
    for line in collector_events:
        validator.validate(json.loads(line))


def test_schema_accepts_oversize_and_dropped_diagnostics():
    schema = json.loads(files("annealage_ember").joinpath("jsonlog.schema.json").read_text())
    validator = Draft202012Validator(schema)
    event = {
        "service": "hosted",
        "component": "test",
        "environment": "test",
        "instance": "instance",
        "sequence": 1,
        "message": "message",
        "job_id": "x" * 20000,
    }
    oversized = json.loads(jsonlog._serialise(event))
    assert oversized["error_code"] == "log_oversized"
    validator.validate(oversized)

    read_fd, write_fd = os.pipe()
    handler = jsonlog.JsonHandler(
        write_fd, service="hosted", component="test", environment="test", queue_size=0
    )
    logger = logging.getLogger("schema-drop-test")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        logger.info("dropped")
        handler.close()
    finally:
        logger.removeHandler(handler)
        os.close(write_fd)
    try:
        dropped = [json.loads(line) for line in os.read(read_fd, 65536).splitlines()]
    finally:
        os.close(read_fd)
    assert any(event.get("error_code") == "log_dropped" for event in dropped)
    for event in dropped:
        validator.validate(event)
