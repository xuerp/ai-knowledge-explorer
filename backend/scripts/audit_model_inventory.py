import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.model_inventory import intake, offline

if __name__ == "__main__":
    print(
        json.dumps(
            offline(intake(Path(sys.argv[1]).read_text(encoding="utf-8-sig"))),
            ensure_ascii=False,
            indent=2,
        )
    )
