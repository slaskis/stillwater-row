#!/usr/bin/env python3
"""Renders every cox line as an audio clip with Kokoro, for ios/Voice.

    pip install kokoro-onnx soundfile numpy      (ffmpeg must be on the PATH)
    curl -LO https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx
    curl -LO https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin
    python3 generate.py --model kokoro-v1.0.onnx --voices voices-v1.0.bin [--list]

Clips are named after a hash of voice + text, so a rerun only renders what changed. Lines are read from the
Swift sources where they are fixed, and enumerated here where they carry numbers or names. The lookup rules
(whole line first, then pieces) live in Core/VoiceLines.swift; key() and pieces() below must match them.
"""
import argparse, hashlib, json, os, re, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "..", "StillwaterRow")
OUT = os.path.join(HERE, "..", "..", "Voice")

COX = ("am_michael", "en-us", 1.05)
RIVALS = {"Old Man Svensson": ("bm_george", "en-gb", 1.0), "Ingrid Holm": ("bf_emma", "en-gb", 1.05)}


def src(rel):
    with open(os.path.join(APP, rel), encoding="utf-8") as f:
        return f.read()


def key(text):
    s = " ".join(w for w in re.split("[ \n]", text.replace("|", " ").lower()) if w)
    return s.rstrip(".!?,:")


def pieces(text):
    out = []
    for part in text.split("|"):
        cur = ""
        for i, c in enumerate(part):
            cur += c
            if c in ".!?" and (i + 1 == len(part) or part[i + 1] == " "):
                out.append(cur)
                cur = ""
        out.append(cur)
    return [p.strip() for p in out if key(p)]


# ---- how things are said ----

ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
TENS = "_ _ twenty thirty forty fifty".split()


def words(n):
    return ONES[n] if n < 20 else TENS[n // 10] + ("" if n % 10 == 0 else " " + ONES[n % 10])


def spoken_split(sec):          # mirrors Fmt.spokenSplit
    m, r = sec // 60, sec % 60
    if r == 0:
        return f"{m} flat", f"{words(m)} flat"
    return (f"{m} oh {r}", f"{words(m)} oh {words(r)}") if r < 10 else (f"{m} {r}", f"{words(m)} {words(r)}")


def spoken_distance(m):         # mirrors Fmt.spokenDistance
    if m < 1000:
        return f"{m} metres", f"{m} metres"
    if m % 1000 == 0:
        return f"{m // 1000} k", f"{words(m // 1000)} K"
    return f"{m / 1000:.1f} k", f"{words(m // 1000)} point five K"


def spoken_rest(s):             # mirrors RowGame.spokenRest
    if s < 60:
        return f"{s} seconds"
    if s % 60:
        return f"{s // 60} minute {s % 60}"
    return f"{s // 60} minute" + ("s" if s >= 120 else "")


# Swedish names and a few figures, respelled so an English voice gets close.
SAY = [
    (r"Göta kanal", "Yerta kanahl"), (r"Söderköping", "Serder-sherping"), (r"Sjötorp", "Sher-torp"),
    (r"Töreboda", "Tur-eh-booda"), (r"Fjäderholmarna", "Fyedder-holmarna"), (r"Strömkajen", "Strerm-kai-en"),
    (r"Stavsnäs", "Stahvs-nace"), (r"Karlsborg", "Karls-bor-y"), (r"Vänern", "Venn-ern"), (r"Vättern", "Vett-ern"),
    (r"Motala", "Moo-tahla"), (r"\bBerg\b", "Bairy"), (r"Viken", "Veeken"), (r"Sandhamn", "Sand-hamn"),
    (r"Allemansrätten", "Allemans-retten"), (r"Falu red", "Fahloo red"), (r"Falun", "Fahloon"),
    (r"\b1832\b", "eighteen thirty-two"), (r"\b1829\b", "eighteen twenty-nine"), (r"\b1896\b", "eighteen ninety-six"),
    (r"58,000", "fifty-eight thousand"), (r"30,000", "thirty thousand"),
    (r"1,000 m\b", "one thousand metres"), (r"1,500 m\b", "fifteen hundred metres"), (r"2,000 m\b", "two thousand metres"),
    (r"\b500 m\b", "five hundred metres"), (r"\b500s\b", "five hundreds"), (r"\b2K\b", "two K"),
]


def say(text):
    for pat, to in SAY:
        text = re.sub(pat, to, text)
    return text


# ---- collecting the lines ----

lines = {}   # key -> (spoken text, voice, joins)


def add(text, spoken=None, voice=COX, whole=True):
    """Adds a line and each of its pieces. `spoken` overrides how a single-piece line is pronounced."""
    ps = pieces(text)
    if whole and len(ps) > 1 and "|" not in text:
        lines.setdefault(key(text), (say(text.strip()), voice, False))
    for p in ps:
        said = spoken if (spoken and len(ps) == 1) else say(p)
        lines.setdefault(key(p), (said, voice, p.endswith(",")))


def literals(code):
    return [bytes(m, "utf-8").decode("unicode_escape").encode("latin-1").decode("utf-8") if "\\u" in m else m
            for m in re.findall(r'"((?:[^"\\]|\\.)*)"', code)]


def collect():
    game = src("Game/RowGame.swift")
    # Fixed lines: the string literals in every statement that speaks. Pieces with a value in them are
    # enumerated further down; their fixed neighbours ("Hold them off!") are picked up here.
    rows = game.splitlines()
    i = 0
    while i < len(rows):
        if not re.search(r"cox\.say|Cox\.pick|once\(", rows[i]):
            i += 1
            continue
        stmt, depth = rows[i], rows[i].count("(") - rows[i].count(")")
        while depth > 0 and i + 1 < len(rows):
            i += 1
            stmt += " " + rows[i].strip()
            depth += rows[i].count("(") - rows[i].count(")")
        i += 1
        for lit in literals(stmt):
            if not re.search(r"[A-Za-z]", lit) or not re.search(r"[.!?,]\s*$", lit):
                continue
            if "\\(" not in lit:
                add(lit)
            else:
                for p in pieces(lit):
                    if "\\(" not in p and not p.endswith(","):
                        add(p)
    for t in ["Sit ready", "Attention", "Row!"]:
        add(t + ("" if t.endswith("!") else "."))

    # Numbers and names.
    for sec in range(80, 331):
        k, s = spoken_split(sec)
        add(k + ".", s + ".")
    for lead in ["Target,", "Beat this split,", "Split,", "Sitting at,"]:
        add(lead)
    for m in range(500, 25001, 500):
        k, s = spoken_distance(m)
        add(f"{k}.", f"{s}.")
        add(f"That's {k}.", f"That's {s}.")
        add(f"{k} gone.", f"{s} gone.")
    for n in list(range(2, 31)) + list(range(35, 301, 5)):
        add(f"Up {n} metres.")
        add(f"Down {n} metres.")
    for n in range(3, 61):
        add(f"{n} percent faster.")
    for n in range(3, 31):
        add(f"{n} in a row!")
    for n in range(1, 13):
        add(f"Rep {n}.")
    for n in range(1, 8):
        add(f"Position {n}.")
    for s in sorted({spoken_rest(x) for x in list(range(10, 60, 10)) + list(range(60, 301, 30))}):
        add(s + ".")

    rival = src("Core/Rival.swift")
    for name in ["the pace boat", "the target time", "your best", "your last session"]:
        assert f'"{name}"' in rival, name
        add(f"You've taken {name}.")
        add(f"{name[0].upper()}{name[1:]} has gone past.")
        add(f"Dead level with {name}.")

    crews = re.findall(r'Crew\(name: "([^"]+)"', src("Core/Modes.swift") + src("Core/Season.swift"))
    assert len(crews) == 8, crews
    for name in crews:
        add(f"That's {name}.")
        add(f"{name} coming through.")

    season = src("Core/Season.swift")
    events = re.findall(r'SeasonEvent\(id: "ev\d", name: "([^"]+)", place: "[^"]+", goalText: "([^"]+)"', season)
    assert len(events) == 8, events
    for i, (name, goal) in enumerate(events):
        add(f"Event {i + 1}.")
        add(f"{name}.")
        add(f"{goal}.")
    stops = re.findall(r'JourneyStop\(name: "([^"]+)"', season)
    assert len(stops) == 12, stops
    for name in stops:
        add(f"You have reached {name}.")

    # The two rivals' taunts, in their own voices.
    for var, who in [("svensson", "Old Man Svensson"), ("ingrid", "Ingrid Holm")]:
        block = re.search(r"private static let %s = SeasonEvent\.Taunts\((.*?)\n\n" % var, season, re.S).group(1)
        taunts = literals(block)
        assert len(taunts) == 7, taunts
        for t in taunts:
            lines[key(t)] = (say(t), RIVALS[who], False)

    prog = src("Core/Progress.swift")
    medals = re.findall(r'Achievement\(id: "[^"]+", code: "[^"]+", name: "([^"]+)"', prog)
    assert len(medals) == 22, len(medals)
    for name in medals:
        add(f"{name}.")
    ranks = re.findall(r'\(\d+, "([^"]+)"\)', prog.split("static let ranks")[1].split("\n")[0])
    assert len(ranks) == 6, ranks
    for r in ranks:
        add(f"{r}.")
    add("Level up!")
    for n in range(2, 41):
        add(f"Level {n}.")

    world = src("Core/World.swift")
    animals = re.findall(r'case \.\w+: return "([A-Z][a-z-]+(?: [a-z]+)?)"\n', world.split("var rarity")[0].split("enum Animal")[1])
    assert len(animals) == 8, animals
    for a in animals:
        add(f"{a}!")
        for side in ["left", "right"]:
            add(f"{a} on the {side}.")
            add(f"Look, {a.lower()} on the {side} bank.")
    for side in ["left", "right"]:
        add(f"Look, on the {side}.")
    facts = literals(re.search(r"enum Facts \{(.*?)\n    \]", world, re.S).group(1))
    assert len(facts) == 12, len(facts)
    for f in facts:
        assert len(pieces(f)) == 1, f
        add(f)


# ---- rendering ----

def render(todo, model, voices):
    import numpy as np, soundfile as sf
    from kokoro_onnx import Kokoro
    tts = Kokoro(model, voices)
    for n, (name, (spoken, (voice, lang, speed), join)) in enumerate(todo):
        audio, sr = tts.create(spoken, voice=voice, speed=speed, lang=lang)
        audio = np.asarray(audio, dtype=np.float32)
        loud = np.flatnonzero(np.abs(audio) > 0.012)
        if len(loud):
            audio = audio[max(0, loud[0] - int(0.01 * sr)): loud[-1] + int(0.03 * sr)]
        rms = float(np.sqrt(np.mean(audio ** 2))) or 1.0
        audio = np.clip(audio * min(0.1 / rms, 0.95 / (float(np.max(np.abs(audio))) or 1.0)), -1, 1)
        fade = int(0.008 * sr)
        audio[-fade:] *= np.linspace(1, 0, fade, dtype=np.float32)
        # The pause before whatever comes next: short after a lead-in ("Target,"), longer after a sentence.
        audio = np.concatenate([audio, np.zeros(int((0.07 if join else 0.24) * sr), dtype=np.float32)])
        with tempfile.NamedTemporaryFile(suffix=".wav") as tmp:
            sf.write(tmp.name, audio, sr, subtype="PCM_16")
            subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", tmp.name, "-ac", "1", "-c:a", "aac", "-b:a", "48k",
                            os.path.join(OUT, name)], check=True)
        if n % 25 == 0:
            print(f"{n}/{len(todo)}  {spoken}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="kokoro-v1.0.onnx")
    ap.add_argument("--voices", default="voices-v1.0.bin")
    ap.add_argument("--list", action="store_true", help="print the lines without rendering")
    args = ap.parse_args()
    collect()
    if args.list:
        for k, (spoken, voice, _) in lines.items():
            print(f"{voice[0]:11} {k!r:60} {spoken}")
        print(len(lines), "lines", file=sys.stderr)
        return
    os.makedirs(OUT, exist_ok=True)
    manifest, todo = {}, []
    for k, (spoken, voice, join) in lines.items():
        name = hashlib.sha1(f"{voice}|{join}|{spoken}".encode()).hexdigest()[:12] + ".m4a"
        manifest[k] = name
        if not os.path.exists(os.path.join(OUT, name)):
            todo.append((name, (spoken, voice, join)))
    print(len(lines), "lines,", len(todo), "to render", flush=True)
    render(todo, args.model, args.voices)
    for f in os.listdir(OUT):
        if f.endswith(".m4a") and f not in manifest.values():
            os.remove(os.path.join(OUT, f))
    with open(os.path.join(OUT, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"voice": "Michael", "clips": manifest}, f, ensure_ascii=False, indent=0, sort_keys=True)
    print("done:", len(manifest), "clips")


if __name__ == "__main__":
    main()
