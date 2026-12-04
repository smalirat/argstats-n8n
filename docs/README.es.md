# ArgStats · Actualizaciones con n8n

[English](../README.md) · **Español**

Pipeline semanal que mantiene actualizada la base de datos de [**ArgStats**](https://github.com/smalirat/arg-stats).

Lo orquesta **n8n**, y el trabajo pesado lo hacen scripts de **Python** basados en [**arg-football-scrapper**](https://github.com/smalirat/arg-football-scrapper): scraping con un navegador automatizado y carga agrupada a **PostgreSQL en Supabase**.

| Categoría | Workflow |
|---|---|
| Liga Profesional (Apertura, Clausura y playoffs) | `argstats-liga-profesional.json` |
| Primera Nacional | `argstats-primera-nacional.json` |
| Primera B Metropolitana | `argstats-primera-b-metro.json` |
| Federal A | `argstats-federal-a.json` |
| Copa Argentina | `argstats-copa-argentina.json` |

## Cómo funciona

Los cinco workflows tienen el mismo flujo. Lo único que cambia es el nodo *Category Config*, donde se definen liga, temporada, filtro y tope por corrida.

![Workflow de n8n](workflow.png)

1. **Fixture y tablas.** Un solo pedido por categoría. La respuesta se guarda y se reutiliza para cargar las posiciones.
2. **Qué falta.** Una consulta a la base devuelve los partidos terminados que no están cargados o están incompletos (sin resultado o sin detalle de jugadores).
3. **Bajada.** Un único navegador para toda la corrida, con pausas al azar entre pedidos. Cada partido se guarda como JSON. Si un partido terminado ya está guardado, no se vuelve a pedir.
4. **Carga.** Los JSON se convierten en filas y se escriben con un `INSERT … ON CONFLICT` multi-fila por tabla, en una sola transacción. Si algo falla, se reintenta partido por partido para aislar el que rompe.

## Decisiones técnicas

- **Scraping separado de la carga.** Si falla la base, los JSON quedan guardados y la próxima corrida los carga sin volver a pedirlos, así que a la fuente solo se le pide lo indispensable.
- **Carga agrupada.** La primera versión hacía ~350 consultas por partido (una por jugador, evento y tiro). Contra Supabase, a ~160 ms por consulta, eso daba ~1 minuto por partido. Agrupando por tabla son unas pocas consultas por corrida: 300 partidos se cargan en ~2 s.
- **IDs que cambian.** La fuente le cambia el ID a un partido cuando confirma su fecha. Para no duplicarlo, cuando llega un ID nuevo se reemplaza el partido sin jugar del mismo cruce y edición (ventana de ±21 días). Un partido con resultado nunca se borra.
- **Estadísticas completas por jugador.** Además de minutos, goles, xG y puntaje, cada fila de jugador y partido guarda como columnas las métricas que también publican otras fuentes (pases, centros, ocasiones creadas, regates, entradas, intercepciones, duelos, faltas, penales, atajadas...) y en una columna JSONB `fotmob` lo que es propio de FotMob (acciones defensivas, salidas del arquero, jugador del partido...), sin repetir nada. Las tarjetas salen de los eventos del partido, cada alineación guarda el minuto en que el jugador entró o salió, y cada gol su asistencia: con eso, el ascenso (donde la fuente no publica estadísticas de jugadores) igual tiene tablas de plantel.
- **Formatos que cambian.** El formato de los JSON de FotMob cambia cada tanto. Por ejemplo, la fuente pasó de `"Liga Profesional Clausura"` + ronda `"13"` a `"Liga Profesional Argentina"` + `"Clausura - Round 13"`. El ETL normaliza todo al formato histórico de la base, playoffs incluidos (`"Apertura - Quarter-finals"` → edición `… Apertura Playoff`, ronda `1/4`). Desde el Clausura 2026, además, goles y tarjetas llegan con `eventId` 0: se les da un ID negativo estable por partido para no perderlos. Por eso puede ser necesario actualizar algunos scripts de vez en cuando.
- **Dos categorías en una liga.** La fuente trae B Metro y Federal A juntos. Se separan según las tablas en las que figuran los equipos de cada partido (462 y 511 partidos en 2026, sin casos mixtos).
- **Backlog sin trabar lo nuevo.** Cada corrida baja como máximo 150 partidos: primero los que no tienen resultado en la base y después el resto, de los más recientes a los más viejos. En el ascenso la fuente no publica el detalle de jugadores, así que esos partidos siempre figuran "incompletos": sin este orden ocupaban todo el tope y los resultados nuevos quedaban atrás.
- **Partidos reprogramados.** La fuente confirma día y horario de los partidos pendientes pocos días antes. Cada corrida actualiza la fecha de los que ya están en la base.
- **Un solo criterio para estados y temporadas.** El estado sale de una sola función (`resultado_partido`): terminado es FT, AET o Pen; sin terminar es `N/A` y sin resultado (NULL, no 0-0). La temporada se guarda sin la etapa (`"2026 - Clausura"` → `2026`). En las copas la fuente publica el cruce antes de definirse, con un equipo provisorio (`"Banfield/Boca Juniors"`): al cargar el detalle se reemplaza por el real. Las tablas de posiciones solo se cuelgan de ediciones con partidos, así no aparecen torneos vacíos.

## Estructura

```
├── README.md                   README principal (inglés)
├── start-n8n.ps1               Levanta n8n con las rutas del proyecto
├── docs/
│   ├── README.es.md            Este README, en español
│   └── workflow.png            Captura del workflow en n8n
└── project/
    ├── workflows/              Un workflow de n8n por categoría (JSON exportado)
    ├── scripts/
    │   ├── fotmob_sync.py      Scraping: fixtures y detalle de partidos (sin base de datos)
    │   ├── load_matches.py     Carga de partidos (sin navegador)
    │   ├── load_standings.py   Carga de posiciones
    │   ├── load_profiles.py    Carga de páginas de jugador y de equipo
    │   ├── fotmob_etl.py       Normalización y escritura agrupada en PostgreSQL
    │   └── fotmob_perfiles.py  Lo mismo, para las páginas de jugador y de equipo
    ├── requirements.txt
    └── .env.example
```

No se versionan:
- `data/`: la base de n8n, con credenciales e historial de ejecuciones.
- `project/.runtime/`: el perfil del navegador, los JSON descargados y los backups.
- `project/.venv/` y `.env`.
- `app/` y `npm-cache/`: restos de la instalación de n8n con npm.

## Correrlo

Requiere Python 3.13 (nodriver todavía no anda con 3.14), Node.js con n8n (`npm i -g n8n`) y Chrome.

```powershell
cd project
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env          # ARGSTATS_DB_URL = connection string de PostgreSQL / Supabase
cd ..
```

Con n8n apagado, importar los workflows:

```powershell
$env:N8N_USER_FOLDER = "$PWD\data"; n8n import:workflow --separate --input=project\workflows
```

Levantar n8n, crear la credencial *Postgres account* apuntando a la misma base y ejecutar el workflow de una categoría:

```powershell
powershell -ExecutionPolicy Bypass -File .\start-n8n.ps1     # http://localhost:5678
```

Los workflows comparten el perfil del navegador, así que se corren de a uno. Los *Schedule Trigger* están escalonados cada 30 minutos.

Las páginas de jugador y de equipo (nacimiento, altura, trayectoria, valores de mercado, títulos, técnicos, historial en la liga) no están en los workflows. Cambian poco, así que se bajan a mano cada tanto (por defecto se saltean las que se bajaron hace menos de 30 días):

```powershell
cd project
.\.venv\Scripts\python.exe scripts\fotmob_sync.py profiles --kind team --ids 10077,10079
.\.venv\Scripts\python.exe scripts\load_profiles.py --kind team          # todas las páginas de equipo guardadas
```

### Temporada nueva

Los workflows usan `season = 'auto'`: cada corrida toma la temporada actual de FotMob (`"2027 - Apertura"`, después `"2027 - Clausura"`), y si la nueva todavía no tiene partidos terminados también baja la anterior, para no perder las últimas fechas. No hay que tocar nada al cambiar de año. Al arrancar cada torneo conviene revisar:

1. **El nombre de las ediciones.** Correr un workflow y mirar en *Sync Summary* las ediciones cargadas. Si FotMob cambia el formato (otro nombre de liga o de ronda), hay que agregarlo en `normalizar_ronda`, `normalizar_torneo` o `ALIAS_LIGA` de `fotmob_etl.py`.
2. **Las tablas omitidas.** `standings.skipped` en *Sync Summary* lista las tablas cuya edición todavía no tiene partidos. Es normal en la primera fecha: se cargan en la corrida siguiente. Si sigue apareciendo, el nombre de la tabla no coincide con el de los partidos (ver `edicion_de_tabla`).
3. **Categorías nuevas o que se separan.** Si FotMob publica una categoría con otro ID de liga, hay que copiar un workflow y cambiar `leagueId`. Si separa o junta categorías (como B Metro y Federal A en la 9213), hay que revisar `tableFilter`.
4. **Los controles.** `deploy/verificar-base.sql` (repo arg-stats) corre antes de cada publicación y frena si encuentra temporadas con etapa, ediciones sin partidos, resultados en partidos sin jugar o equipos que no son los del partido.

Para corregir datos viejos con el criterio actual, sin pedirle nada a FotMob: `python scripts/normalizar_partidos.py` (muestra qué cambiaría) y `--aplicar`.
