"""Kafka producer and consumer. Without Kafka the API handles events directly."""
import json
import logging
import os

TOPIC = "shipment.delayed"
BOOTSTRAP = os.getenv("KAFKA_BOOTSTRAP")


def publish(event: dict):
    from kafka import KafkaProducer
    producer = KafkaProducer(bootstrap_servers=BOOTSTRAP,
                             value_serializer=lambda v: json.dumps(v).encode())
    producer.send(TOPIC, event).get(timeout=10)
    producer.close()


def process(raw: bytes, handler, dead_letter) -> None:
    """Handle one message. Bad messages go to the dead letter topic.
    Other errors (database down) propagate, so the offset is not committed."""
    try:
        logging.info("Created case %s", handler(json.loads(raw)))
    except (ValueError, KeyError, TypeError):
        logging.exception("Bad event, moved to dead letter topic")
        dead_letter(raw)


def consume():
    from kafka import KafkaConsumer, KafkaProducer

    from .db import init_db
    from .service import handle_delay

    init_db()
    consumer = KafkaConsumer(TOPIC, bootstrap_servers=BOOTSTRAP, group_id="agents",
                             enable_auto_commit=False, auto_offset_reset="earliest")
    dead = KafkaProducer(bootstrap_servers=BOOTSTRAP)
    for msg in consumer:
        process(msg.value, handle_delay,
                lambda raw: dead.send(f"{TOPIC}.dead", raw).get(timeout=10))
        consumer.commit()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    consume()
