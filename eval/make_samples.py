"""Generate spoken test clips for the correction cases with Gemini TTS.

    python -m eval.make_samples            # writes eval/samples/<case>-<turn>.wav

Synthetic voices are a convenient starting point. Real recordings of shop
owners are better: record the same sentences on a phone, save them with the
same file names, and the other scripts will pick them up.
"""

import argparse
import json
import time
from pathlib import Path

from google import genai
from google.genai import types

from app.agent import make_client
from app.config import get_settings
from eval.audio import pcm16_to_float, resample, write_wav

CASES = Path("eval/cases/corrections.json")
TTS_RATE = 24_000
VOICES = ("Kore", "Puck", "Charon", "Aoede")
STYLE = (
    "Say this like a busy shopkeeper in North India talking at the counter, natural Hinglish, "
    "with the hesitation and self-correction exactly as written: "
)


def synthesize(client: genai.Client, model: str, text: str, voice: str) -> bytes:
    response = client.models.generate_content(
        model=model,
        contents=STYLE + text,
        config=types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice))
            ),
        ),
    )
    return response.candidates[0].content.parts[0].inline_data.data


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default="gemini-3.1-flash-tts-preview")
    parser.add_argument("--out", type=Path, default=Path("eval/samples"))
    args = parser.parse_args()

    client = make_client(get_settings())
    references: dict[str, str] = {}
    for index, case in enumerate(json.loads(CASES.read_text(encoding="utf-8"))):
        if case.get("text_only"):
            continue
        for turn, text in enumerate(case["turns"]):
            name = f"{case['id']}-{turn}.wav"
            references[name] = text
            path = args.out / name
            if path.exists():
                continue
            pcm = synthesize(client, args.model, text, VOICES[index % len(VOICES)])
            write_wav(path, resample(pcm16_to_float(pcm), TTS_RATE, 16_000))
            print(f"wrote {path}")
            time.sleep(1)  # stay well inside rate limits
    (args.out / "references.json").write_text(json.dumps(references, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
