"""
Copia los workflows exportados (escritos para Windows) pasando los comandos a Linux:
    "%ARGSTATS_INGEST_DIR%\\.venv\\Scripts\\python.exe" "%ARGSTATS_INGEST_DIR%\\scripts\\x.py"
 -> "$ARGSTATS_INGEST_DIR/.venv/bin/python" "$ARGSTATS_INGEST_DIR/scripts/x.py"
Los workflows quedan inactivos: los corre el programador cuando el calendario lo pide.

    python workflows_linux.py <carpeta origen> <carpeta destino>
"""
import json
import sys
from pathlib import Path

origen, destino = Path(sys.argv[1]), Path(sys.argv[2])
destino.mkdir(parents=True, exist_ok=True)

for archivo in sorted(origen.glob("*.json")):
    wf = json.loads(archivo.read_text(encoding="utf-8"))
    for nodo in wf["nodes"]:
        if nodo["type"].endswith("executeCommand"):
            c = nodo["parameters"]["command"]
            c = c.replace("%ARGSTATS_INGEST_DIR%\\.venv\\Scripts\\python.exe", "$ARGSTATS_INGEST_DIR/.venv/bin/python")
            c = c.replace("%ARGSTATS_INGEST_DIR%\\scripts\\", "$ARGSTATS_INGEST_DIR/scripts/")
            if "%" in c.split("{{")[0] or "\\" in c.split("{{")[0]:
                raise SystemExit(f"{archivo.name}/{nodo['name']}: quedó una ruta de Windows: {c[:120]}")
            nodo["parameters"]["command"] = c
    wf["active"] = False
    (destino / archivo.name).write_text(json.dumps(wf, ensure_ascii=False), encoding="utf-8")
    print(archivo.name)
