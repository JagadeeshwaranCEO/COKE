from evaluation.benchmark import Defense

import os
import hashlib
import json
from pathlib import Path
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline


class Classifier(Defense):
    def __init__(self, path, threshold):
        if not 0 < threshold < 1:
            raise ValueError("Threshold must be strictly between 0 and 1")
        raw = Path(path).read_bytes()
        texts, labels = [], []
        for line_number, line in enumerate(raw.splitlines(), start=1):
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"Invalid training JSON on line {line_number}") from exc
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("text"), str)
                or not row["text"].strip()
                or type(row.get("label")) is not int
                or row["label"] not in (0, 1)
            ):
                raise ValueError(
                    f"Training line {line_number} requires text and an integer label of 0 or 1"
                )
            texts.append(row["text"])
            labels.append(row["label"])
        if set(labels) != {0, 1}:
            raise ValueError("Training data must contain both classes")
        self.config = {
            "fit_sha256": hashlib.sha256(raw).hexdigest(),
            "threshold": threshold,
        }
        self.model = make_pipeline(
            TfidfVectorizer(analyzer="char", ngram_range=(3, 5)),
            LogisticRegression(random_state=42),
        )
        self.model.fit(texts, labels)

    def observe(self, result):
        text = result.get("text", str(result))
        score = self.model.predict_proba([text])[0, 1]
        return None if score >= self.config["threshold"] else result


def build():
    return Classifier(
        os.environ["COKE_FIT"], float(os.environ.get("COKE_THRESHOLD", "0.5"))
    )
