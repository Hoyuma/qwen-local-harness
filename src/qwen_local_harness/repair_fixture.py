"""One reviewed CPython return-expression repair fixture."""
import json
from .repair import evaluate

row, = evaluate(seeds=(42,), case_names=("leapdays",))
print(json.dumps(row))
