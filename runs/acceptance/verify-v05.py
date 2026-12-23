"""Сверка записей приёмки v0.5 из клона с тегами, без сети и БД."""
import hashlib
import json
import subprocess

from scripts.acceptance_cycle import verify
from scripts.check_acceptance import ROOT, RUNS, proof, read, require, verify_security
from scripts.economics import calls, load_sample, local_share


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def check_browser():
    seen = set()
    for mode in ("normal", "reserve", "post", "local"):
        data = proof("browser-local-check" if mode == "local" else f"browser-{mode}-v05")
        first, second = data["turns"]
        for turn in (first, second):
            trace = turn["trace_id"]
            require(trace and trace not in seen and not turn["audit"], mode)
            seen.add(trace)
            cloud = mode == "reserve" or (turn is second and mode != "local")
            expected = "cloud" if cloud else "local"
            version = "v0.5" if mode == "post" else "v0.4"
            rows = turn["llm"]
            require({(r["provider"], r["model_version"]) for r in rows} == {(expected, version)}, mode)
            if mode != "local":
                require(turn["raw_marker_count"] == 0 and turn["receipt_count"] ==
                        turn["mask_count"] == (len(rows) if cloud else 0), trace)
                if cloud and turn is second:
                    require(turn["allowed_card_visible"] is True, trace)
        if mode == "local":
            require(data["notice_complex"] and data["profile_mode"] == "local_only", mode)
    retry = proof("browser-retry-check")
    first, second = retry["turns"]
    ticket, = retry["tickets"]
    event, = first["audit"]
    require(retry["drop_first"] and retry["delivery_repeated"] and ticket["original_time"]
            and ticket["trace_id"] == first["trace_id"] != second["trace_id"]
            and not second["audit"] and event["outcome"] == "escalated", "Повтор тикета")


def check_versions(cycle):
    history, sha = proof("versions-v05"), proof("sha-v05")
    require(history["candidate"] == cycle["head"] == git("rev-parse", "v0.5^").decode().strip(),
            "Неверная ревизия кандидата")
    registry = read(ROOT / "versions.json")
    require(registry == json.loads(git("show", "v0.5:versions.json"))
            and registry["current"] == "v0.5", "Реестр")
    entry = registry["releases"]["v0.5"]
    require(entry["run_id"] == cycle["green_id"] == history["green"]
            and entry["run"] == "runs/" + cycle["green"], "Гейт выпуска")
    for name in ("manifest.json", "metrics.json", "report.md"):
        path = entry["run"] + "/" + name
        require((ROOT / path).read_bytes() == git("show", "v0.5:" + path), path)
    require(sha["expected"] == registry["models"][entry["model"]]["sha256"] != sha["wrong"]
            and sha["restored"] and [t["code"] for t in sha["checks"]] == [0, 0, 1, 1, 0]
            and all(t["reason"] == "sha256_matches" for t in sha["checks"][2:4]), "Подмена GGUF")
    phases = ["new", "rollback", "old", "return", "restored"]
    targets = ["v0.5", "v0.4", "v0.4", "v0.5", "v0.5"]
    for row, phase, version in zip(history["steps"], phases, targets, strict=True):
        lines = row["checks"]
        require(row["phase"] == phase and row["version"] == version
                and "smoke-батарея: 3/3 зелёные" in lines, phase)
        if phase in ("rollback", "return"):
            require(lines[0].endswith("→ " + version), phase)
        else:
            require(row["commit"] == git("rev-parse", version).decode().strip()
                    and "[ok ] smoke_battery & llm_calls_model_version " + version in lines, phase)
    costs = history["pricing"]
    require(sum(c["total"] for c in costs) == 57 and all(c["settled"] == c["total"] for c in costs)
            and sum(c["nano_usd"] for c in costs) == 10_623_160, "Квитанции")


if __name__ == "__main__":
    path = RUNS / "cycle-d75133cf3a454a7fb68f479481f3d2db.json"
    verify(path)
    check_versions(read(path))
    check_browser()
    verify_security(proof("attacks-local"), proof("injections")["turns"], proof("guardrail-hybrid-check"))
    profiles = load_sample(RUNS / "acceptance/regular.json")
    for key, count in (("local", 10), ("cloud", 9), ("hybrid", 10)):
        profile = profiles[key]
        source = ROOT / profile["source"]
        require(profile["accepted"] == count and profile["run_id"] ==
                read(source.with_name("manifest.json"))["run_id"] and
                hashlib.sha256(source.read_bytes()).hexdigest() == profile["source_sha256"], key)
    require(local_share(calls(profiles["hybrid"])) == 0.75, "Доля локали")
    print("Сверены протокол, теги, журнал отката, браузер, Guardrail и три серии расходов.")
