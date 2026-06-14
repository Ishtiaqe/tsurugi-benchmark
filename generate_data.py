"""Generate 100,000 synthetic log records and write them to data/logs.jsonl."""
import json
import random
import uuid
from datetime import datetime, timezone
from pathlib import Path

from faker import Faker

SEED_KEYWORDS = [
    "network", "timeout", "latency", "failure", "database",
    "exception", "overflow", "connection", "threshold", "retry",
    "corrupt", "mismatch", "stale", "collision", "deadlock",
    "cache", "serialization", "migration", "rollback", "panic",
]

NUM_RECORDS = 10_000_000
SEED_INJECTION_RATE = 0.05  # 5% of records contain a seed keyword

DATA_DIR = Path(__file__).parent / "data"


def main() -> None:
    Faker.seed(42)
    random.seed(42)
    fake = Faker("en_US")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    jsonl_path = DATA_DIR / "logs.jsonl"
    keywords_path = DATA_DIR / "seed_keywords.json"

    print(f"Generating {NUM_RECORDS:,} records → {jsonl_path}")

    with jsonl_path.open("w", encoding="utf-8") as fh:
        for i in range(NUM_RECORDS):
            record_id = str(uuid.uuid4())
            ts = fake.date_time_between(
                start_date="-30d", end_date="now", tzinfo=timezone.utc
            ).isoformat().replace("+00:00", "Z")
            amount = round(random.uniform(0.0, 10_000.0), 2)
            text = fake.sentence(nb_words=12)
            if random.random() < SEED_INJECTION_RATE:
                keyword = random.choice(SEED_KEYWORDS)
                text = text.rstrip(".") + f" Error: {keyword} occurred."

            fh.write(json.dumps({
                "id": record_id,
                "timestamp": ts,
                "amount": amount,
                "message_text": text,
            }) + "\n")

            if (i + 1) % 500_000 == 0:
                print(f"  {i + 1:,} / {NUM_RECORDS:,}")

    keywords_path.write_text(json.dumps(SEED_KEYWORDS, indent=2))
    print(f"\nDone. Seed keywords written to {keywords_path}")


if __name__ == "__main__":
    main()
