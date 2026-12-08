import argparse
import json
from pathlib import Path
from .matching.engine import evaluate

parser = argparse.ArgumentParser(description="Evaluate a confirmed task snapshot (01–03)")
parser.add_argument("input")
parser.add_argument("--output")
args = parser.parse_args()
result = json.dumps(evaluate(json.loads(Path(args.input).read_text(encoding="utf-8"))), ensure_ascii=False, indent=2)
if args.output:
    Path(args.output).write_text(result, encoding="utf-8")
else:
    print(result)
