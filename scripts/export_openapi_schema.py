"""Export the current FastAPI response contracts without starting the app."""

import argparse
import json
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="Path to the OpenAPI JSON")
    args = parser.parse_args()
    output = Path(args.output)

    # Import only after parsing (so --help needs no application dependencies).
    # Do not use TestClient or serve the ASGI app: either can run startup hooks.
    from api.main import app

    schema = app.openapi()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(schema, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
