# Notifications & Webhook

Push-Benachrichtigungen laufen über einen lokalen **ntfy**-Server. Benutzer-Entscheidungen werden über **Action Buttons** in der ntfy-App getriggert, die HTTP-Requests an den eingebetteten **FastAPI**-Server senden.

## Ablauf

```mermaid
sequenceDiagram
    participant PL as Pipeline
    participant NTFY as ntfy Server
    participant PHONE as 📱 Handy
    participant API as FastAPI (:8000)
    participant FS as Dateisystem

    PL->>NTFY: HTTP POST (Nachricht + JPEG)
    NTFY->>PHONE: Push-Notification
    PHONE->>API: POST /action?token=…&action=…&file=…
    API->>API: Token prüfen
    API->>FS: Datei verschieben
    API-->>PHONE: 200 OK
```

## Sicherheit

- Ein `SECRET_TOKEN` (aus `.env`) wird in die Callback-URLs der Action Buttons eingebettet.
- Jeder Request an `POST /action` wird gegen diesen Token geprüft. Bei Mismatch → `403 Forbidden`.
- Optional: ntfy Access-Token (`NTFY_TOKEN`) als `Authorization: Bearer`-Header für geschützte Topics.
- Kein HTTPS nötig – alles läuft im lokalen Netzwerk.

## Benachrichtigungen (ntfy)

Alle Benachrichtigungen werden als HTTP POST an die konfigurierte `NTFY_URL` gesendet. Implementiert in `src/notifier.py` (`NtfyNotifier`-Klasse).

### Auto-filed (bestehende Kategorie)
Text-only Push:
```
Titel: ✅ Automatisch abgelegt
Tags:  ✅📂

Datei 2025-03-15_Steuerbescheid.pdf erfolgreich nach Finanzen/Steuern verschoben.
```

### Neue Kategorie vorgeschlagen
Push mit JPEG-Preview (Seite 1) als Attachment + 4 Action Buttons:
```
Titel: Neues Dokument einordnen
Tags:  📄
Bild:  [Seite 1 als JPEG-Attachment]

📄 Neuer Ordner vorgeschlagen

Datei: 2025-03-15_Mietvertrag.pdf
Vorgeschlagener Ordner: Wohnung/Mietverträge

Buttons:
  [ 📂 Erstellen → Wohnung/Mietverträge ]
  [ ➡️ Finanzen/Verträge ]
  [ ➡️ Versicherungen ]
  [ ❌ Ablehnen ]
```

Jeder Button sendet per `method=POST` einen Request an die Callback-URL. `clear=true` dismissed die Notification nach dem Tap.

### Fehler
Text-only Push mit hoher Priorität:
```
Titel:    ❌ Fehler bei Verarbeitung
Priorität: high
Tags:      🚨

Datei: scan.pdf
Fehler: No text extractable (even after OCR).

Die Datei wurde nach /app/error verschoben.
```

## ntfy HTTP Headers

| Header | Verwendung |
|---|---|
| `X-Title` | Titel der Notification |
| `X-Message` | Nachrichtentext (bei Attachment-Upload) |
| `X-Filename` | Dateiname des JPEG-Attachments |
| `X-Priority` | Priorität (`high` bei Fehlern) |
| `X-Tags` | Emoji-Tags für visuelle Kennzeichnung |
| `X-Actions` | Action Buttons (Typ `http`, mit Callback-URL) |
| `Authorization` | Optional: `Bearer {NTFY_TOKEN}` |

## Webhook-Endpunkte (FastAPI)

Implementiert in `src/webhook.py`.

### `POST /action`

Empfängt ntfy Action-Button Callbacks.

**Query-Parameter:**
| Parameter | Typ | Beschreibung |
|---|---|---|
| `token` | string | Secret Token (muss `SECRET_TOKEN` aus `.env` entsprechen) |
| `action` | string | `create`, `alt1`, `alt2` oder `reject` |
| `file` | string | Dateiname in `/app/pending` |

**Aktionen:**
| Action | Verhalten |
|---|---|
| `create` | Erstellt `suggested_category` in `/app/archive/`, verschiebt Datei dorthin |
| `alt1` | Verschiebt Datei nach `/app/archive/{alternative_1}/` |
| `alt2` | Verschiebt Datei nach `/app/archive/{alternative_2}/` |
| `reject` | Verschiebt Datei nach `/app/error/` |

**Responses:**
| Status | Bedeutung |
|---|---|
| `200` | Aktion erfolgreich, JSON mit Ergebnis-Meldung |
| `400` | Unbekannte Aktion |
| `403` | Ungültiger Token |
| `404` | Datei nicht in `pending_decisions` oder nicht auf Disk |
| `500` | Fehler bei Dateioperation |

Nach jeder Aktion wird die Datei aus dem `pending_decisions`-Dict entfernt (im `finally`-Block).

### `GET /health`

Health-Check für Monitoring / Docker.

```json
{"status": "ok", "pending": 3}
```

## State

Pending Decisions, recent activity history, and learned correction rules are stored in `StateStore` and persisted atomically to `/app/data/state.json` (plus cached page-1 JPEG previews under `/app/data/previews/`). On startup, `restore_persisted_pending()` restores pending decisions whose documents still exist in `/app/pending`.

## Web Frontend & REST API

The FastAPI server also serves a plain HTML/CSS/JS frontend at `GET /` (assets under `/static/*`). All `/api/*` endpoints require `SECRET_TOKEN` via `Authorization: Bearer <token>`, `X-Secret-Token: <token>`, or `?token=<token>`:

- `GET /api/events` — authenticated Server-Sent Events (SSE) stream pushing `connected` and `update` events (replaces polling so idle open tabs cause no disk I/O or access-log writes)
- `GET /api/dashboard` — counts, categories, pending decisions, inbox queue, recent activity, and errors
- `GET /api/archive?q=&category=` — browse and filter supported documents
- `POST /api/pending/{filename}/decide` — resolve a pending document (`create`, `alt1`, `alt2`, `custom`, `reject`) with optional rename and learning
- `POST /api/archive/correct` — move/rename a wrongly filed document and optionally synthesize a learned rule
- `GET /api/learning/rules`, `POST /api/learning/rules`, `DELETE /api/learning/rules/{rule_id}` — manage AI Memory rules
- `POST /api/errors/action` — retry, manually file, or delete error documents
- `POST /api/inbox/upload?filename=...` — raw binary PDF or Office document upload into `/app/inbox`
- `GET /api/files/preview?source=&path=` — cached/generated page-1 JPEG preview
- `GET /api/files/pdf?source=&path=` — inline PDF stream or a PDF rendering of an Office document
- `GET /api/files/download?source=&path=` — download the source document in its original format
