import re
import sys

NEGATIVE_TERMS = {"do not", "never", "avoid", "don't", "stop", "forbid", "prohibit"}

def negative_framing_detector(text: str) -> list[str]:
    lower = text.lower()
    hits = []
    for term in sorted(NEGATIVE_TERMS):
        pattern = r"\b" + re.escape(term) + r"\b"
        if re.search(pattern, lower):
            hits.append(term)
    return hits

def main():
    import pathlib
    for filename in ["PLAN.md", "GLOSSARY.md", "docs/architecture.md"]:
        text = pathlib.Path(filename).read_text(encoding="utf-8")
        hits = negative_framing_detector(text)
        if hits:
            print(f"{filename} HITS: {hits}")

if __name__ == "__main__":
    main()