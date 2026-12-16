# llm-platform: спецификация

## Состав

| Application     | Namespace       | Источник                                   |
|-----------------|-----------------|--------------------------------------------|
| `llm-platform`  | `argocd`        | root-app, chart `deploy/apps`              |
| `storage`       | —               | `deploy/storage`, StorageClass `platform`  |
| `dns`           | `dns`           | `deploy/dns`, dnsmasq hostPort 53, `*.llm.internal` |
| `edge`          | `edge`          | `deploy/edge`, Traefik IngressRoute, TLS wildcard `*.llm.internal` |
| `traefik`       | `edge`          | chart traefik, DaemonSet hostPort 80/443 (контроллер edge) |
| `traefik-crds`  | —               | `deploy/traefik-crds`, CRD traefik.io/* |
| `argo-rollouts` | `argo-rollouts` | chart argo-rollouts                        |
| `prometheus`    | `monitoring`    | chart prometheus, только server            |
| `clickhouse`    | `platform`      | `deploy/clickhouse`, общий                 |
| `postgres`      | `platform`      | `deploy/postgres`, общий (БД тенантов), NodePort :30432 |
| `langfuse`      | `langfuse`      | chart langfuse, внешний ClickHouse         |
| `litellm`       | `llm`           | `deploy/litellm`, свой Postgres            |
| `n8n`           | `n8n`           | `deploy/n8n`, queue mode, свои Postgres и Redis |
| `dify`          | `dify`          | chart dify + `deploy/dify`, свои Postgres/Redis/Weaviate |
| `embeddings`    | `inference`     | `deploy/inference`, e5-base на CUDA, alias `embed-e5-base` |
| `device-plugins` | `inteldeviceplugins-system` | `deploy/device-plugins`, Intel GPU/NPU plugin'ы (`gpu.intel.com/i915`, `npu.intel.com/accel`) |
| `inference`     | `inference`     | `deploy/inference`, Qwen3-Embedding-0.6B + whisper-large-v3-turbo CT2 + parakeet-tdt-0.6b-v3 на CUDA, LID VoxLingua107 на CPU; alias `embed-qwen3`/`transcribe`/`transcribe-parakeet` |
| `grafana`       | `monitoring`    | chart grafana (grafana-community)          |
| `keycloak`      | `keycloak`      | `deploy/keycloak`, свой Postgres           |

Кластер — k3s на выделенном хосте (`TARGET=k3s`, по умолчанию) или локальный kind
(`TARGET=kind`). Манифесты одинаковы, различаются только адреса NodePort снаружи и
`langfuseURL`/`keycloakUrl`/`grafanaUrl`/`difyHost`/`difyPort`, которые подставляет `make root`.
`difyHost` — базовый домен Dify (поддомены `console.`/`api.`/`app.`/`files.`/`trigger.`/
`enterprise.`), в k3s `dify.llm.internal` (резолвит локальный dnsmasq `deploy/dns`), в kind
`localhost`.

Argo CD ставит `make argocd` из helm (`deploy/bootstrap/argocd-values.yaml`), всё остальное
синхронизируется из git. Argo Rollouts (CRD) и Prometheus (scrape подов по аннотациям
`prometheus.io/*`) работают на весь кластер и доступны тенантам.

Root-app платформы называется `llm-platform`, не `root`: тенанты кладут свои root-app в тот
же Argo CD и должны выбирать уникальные имена. `make wait` ждёт только Application платформы.

## Контракт тенанта

`make tenant NAME=<name> NS=<namespace> BUDGET=<usd> MODELS=<alias,...>` создаёт в namespace
тенанта Secret `platform-llm`:

| Ключ                  | Значение                                        |
|-----------------------|-------------------------------------------------|
| `LLM_BASE_URL`        | `http://litellm.llm:4000` (OpenAI-совместимый)  |
| `LLM_API_KEY`         | virtual key LiteLLM с alias `<name>`            |
| `LANGFUSE_HOST`       | `http://langfuse-web.langfuse:3000`             |
| `LANGFUSE_PUBLIC_KEY` | API-ключи проекта Langfuse `<name>`             |
| `LANGFUSE_SECRET_KEY` |                                                 |

Тенант подключает его через `envFrom: [{secretRef: {name: platform-llm}}]`.

Если у тенанта есть пользователь `<name>_writer` в общем ClickHouse (`deploy/clickhouse`),
`make tenant` кладёт рядом Secret `platform-clickhouse`:

| Ключ                  | Значение                                        |
|-----------------------|-------------------------------------------------|
| `CLICKHOUSE_URL`      | `http://clickhouse.platform:8123`               |
| `CLICKHOUSE_DATABASE` | `<name>`                                        |
| `CLICKHOUSE_USER`     | `<name>_writer`                                 |
| `CLICKHOUSE_PASSWORD` | из `platform/clickhouse-users`                  |

`make tenant` также создаёт в общем Postgres (`deploy/postgres`) роль `<name>` и базу `<name>`
(роль — OWNER) и кладёт рядом Secret `platform-postgres`:

| Ключ               | Значение                                             |
|--------------------|------------------------------------------------------|
| `POSTGRES_HOST`    | `postgres.platform`                                  |
| `POSTGRES_PORT`    | `5432`                                               |
| `POSTGRES_DB`      | `<pg_name>`                                          |
| `POSTGRES_USER`    | `<pg_name>`                                          |
| `POSTGRES_PASSWORD`| из `llm/tenant-<name>`                               |
| `DATABASE_URL`     | `postgresql://<pg_name>:<пароль>@postgres.platform:5432/<pg_name>` |

`<pg_name>` — имя тенанта с `-` → `_` (`voice-demo` → `voice_demo`): дефис недопустим в
идентификаторе Postgres без кавычек, а LiteLLM/Langfuse остаются с исходным `<name>`. ClickHouse —
по-прежнему без `-`: пользователь `<name>_writer` создаётся заранее в deploy/clickhouse, пароль
попадает в под ClickHouse переменной `CH_PASSWORD_<user>`.

- Трейс каждого вызова пишет LiteLLM в проект Langfuse тенанта: у virtual key в
  `metadata.logging` задан колбэк `langfuse_otel` с ключами этого проекта. В проект
  `platform` такие трейсы не дублируются.
- Score и свои трейсы тенант пишет теми же ключами из `platform-llm`, в тот же проект.
- Бюджет ключа — `max_budget` на 30 дней (`budget_duration: 30d`). Сверх бюджета LiteLLM
  отвечает ошибкой, spend виден в LiteLLM UI.
- Для API тенанта зарезервированы NodePort 30000–30009 (в k3s на `HOST:3000x`, в kind на
  `localhost:1300x`). Тенант выбирает свободный порт сам.

## Correlation-id, turnId и трейсы Langfuse

Сквозная корреляция: клиент передаёт `X-Correlation-Id` (UUID сессии, `cid`) на
`transcription.llm.internal` (HTTP) и `asr-stream.llm.internal` (WS handshake), а `X-Request-Id`
(HTTP-транскрибация) — как `turnId`/`requestId` запроса. `streaming-asr` сам назначает на каждую
фразу `turnId` — 32 hex (`uuid4().hex`), уникальный на фразу и реконнект; он добавлен аддитивно в
события `speech.start/partial/speech.end/final` и во все JSON-логи этой фразы. Логи обоих сервисов —
одна JSON-строка на событие (`service`, `event`, `ts`, `cid`, `turnId`, тайминги); `transcription`
пишет `transcription_request`/`transcription_error` без текста транскрипта. Заголовки проходят
через edge без middleware; `Authorization`/токены не логируются.

LiteLLM (`langfuse_otel`, v4 `events_only`) **не использует** `metadata.trace_id` как ID трейса:
код колбэка лишь кладёт его в атрибут `langfuse.trace.id`, а `events_core.trace_id` — это OTel
trace id, сгенерированный сервером (проверено 2026-12-15: при `metadata.trace_id=<32hex>` в
ClickHouse сохранился другой `trace_id`, а переданный виден только в
`metadata_names/metadata_values`). Чтобы трейс находился по 32-hex `turnId`, клиент передаёт
W3C-заголовок:

```http
traceparent: 00-<turnId 32 hex>-<spanId 16 hex>-01
```

Тогда `events_core.trace_id = turnId`, `parent_span_id = spanId`; поля
`metadata.session_id = cid`, `metadata.trace_name = 'voice-demo.turn'`, `metadata.tags` и
`X-Correlation-Id: cid`, `X-Request-Id: turnId` передаются как есть. Проверка доставки (таблицы
`/api/public/traces` в events_only пусты):

```sh
kubectl --context llm-platform -n platform exec clickhouse-0 -- sh -c \
  'clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" --query \
   "SELECT trace_id, session_id, trace_name, tags, name, type FROM default.events_core \
    WHERE trace_id = '"'"'<32hex>'"'"' FORMAT JSONEachRow"'
```

Для stream: `turnId` — платформенный (из `final`), его же нужно слать в `traceparent` и
`metadata.trace_id`. Для push-to-talk исходный `turnId = <cid>#uN` не 32-hex:
`transcription` возвращает в ответе аддитивный заголовок `X-Turn-Id` — 32-hex (`X-Request-Id`
как есть, если уже 32 hex, иначе `sha256(X-Request-Id)[:32]`; без `X-Request-Id` — от `cid`),
тем же `traceId` пишется в JSON-логах `transcription_request`/`transcription_error`. Клиент
шлёт `X-Turn-Id` в `traceparent`/`metadata.trace_id`, а исходный `turnId` — в
`metadata.trace_metadata`/`tags`. Логи LiteLLM-пода по умолчанию `cid`/`turnId` не содержат;
корреляция ищется в логах `inference` по `cid`/`turnId`/`traceId` и в Langfuse/ClickHouse по
`trace_id`/`session_id`.

Логи `inference` — JSON-строки (`ts`, `service`, `event`, `cid`, `turnId`, `utteranceId`,
`consumerId`, `worker`, `gen`, тайминги; у `streaming-asr` ещё `backlogMs/processedMs/
engineQueueChunks`, `audio.gap/drop/summary`, `backpressure`, `engine.resume/pause/idle_reset`;
у `transcription` — `requestId/turnId/traceId`, `audioMs/decodeMs/transcribeMs/totalMs`,
`textLen/status` без текста). Рядом в поде есть не-JSON uvicorn access-логи, поэтому:

```sh
kubectl --context llm-platform -n inference logs deploy/streaming-asr --timestamps \
  | jq -R 'fromjson? // empty' | jq -c 'select(.cid=="<cid>")'
kubectl --context llm-platform -n inference logs deploy/streaming-asr --timestamps \
  | jq -R 'fromjson? // empty' | jq -c 'select(.turnId=="<32hex>")'
kubectl --context llm-platform -n inference logs deploy/transcription --timestamps \
  | jq -R 'fromjson? // empty' | jq -c 'select(.cid=="<cid>")'
```

`STREAMING_LOG_TEXT=1` в `streaming-asr.yaml` сейчас включён для отладки (пишет текст событий;
при `0` вместо текста `<N chars>`). `STREAMING_PAUSE_GATING=1` не подаёт тишину в движок (на
`speech.end` досыпает хвост нулей, на `speech.start` возвращает pre-roll 500 мс), а
`STREAMING_IDLE_RESET_MS=2000` сбрасывает языковой контекст движка после 2 с тишины.

## ClickHouse и Grafana

ClickHouse — один на платформу, в namespace `platform` (общий data plane, рядом общий Postgres
тенантов, там его PVC с трейсами Langfuse и базами тенантов). Пользователи,
профили и квоты — XML в ConfigMap `clickhouse-config`, пароли — из Secret `clickhouse-users`
через env `CH_PASSWORD_<user>` (`<password from_env=.../>`). Базы создаёт PostSync Job
`clickhouse-databases` (`CREATE DATABASE IF NOT EXISTS`). Ручных `CREATE USER` нет.

`grafana_ro`: `readonly=2`, `max_memory_usage` 1 ГБ, `max_execution_time` 30 с,
`max_concurrent_queries_for_user` 4; лимиты можно только уменьшить (constraints min 1 / max),
квота 20000 запросов и 3600 с выполнения в час. Плагин Grafana (clickhouse-go) шлёт
`max_execution_time` = таймаут источника + 5 с, поэтому `queryTimeout` источника — 25.

Grafana: источники `prometheus` и `clickhouse` (uid — контракт для дашбордов тенантов),
база Grafana на PVC. `make grafana-token NAME=<p>` (`scripts/grafana-token.sh`, через admin API
по NodePort) создаёт папку `<p>`, service account `<p>` с ролью Viewer и Edit на эту папку и
токен в `monitoring/grafana-token-<p>`; если секрет есть — печатает сохранённый.

## Общий Postgres

Postgres — один на платформу, в namespace `platform` (`deploy/postgres`), образ
`pgvector/pgvector` — тот же, что в docker-compose соседнего проекта: дампы совместимы в обе
стороны. PostSync Job `postgres-init` держит `CREATE EXTENSION vector` в `template1`: каждая
новая БД наследует расширение. Суперпользователь и пароль — Secret `platform/postgres`
(`make secret`), пароль роли тенанта — в `llm/tenant-<name>`.

Роль и БД тенанта создаёт `make tenant` идемпотентно (роль сверяется с паролем из секрета,
БД не пересоздаётся), удаляет `make tenant-delete` (`DROP DATABASE ... WITH (FORCE)`,
`DROP ROLE`). Изоляция тенантов: `REVOKE CONNECT ... FROM PUBLIC` на каждую БД (у служебной
`postgres` его отзывает Job `postgres-init`), `CONNECTION LIMIT 20`, `statement_timeout` 60 с и
`idle_in_transaction_session_timeout` 5 мин
на роль; тенант может поднять таймауты сессионным `SET`. Квот CPU/памяти на базу у vanilla
Postgres нет: тяжёлому тенанту — отдельный CNPG-кластер в его namespace, платформу менять не
нужно. LiteLLM-овский `litellm-postgres` — отдельный, с общим не смешивается.

Service `postgres` — ещё и NodePort `:30432` (в kind проброшен на `localhost:15432`): приложения
тенантов вне кластера (локальный `npm run dev`) ходят в БД напрямую, пароль роли — из
`llm/tenant-<name>`, как у ClickHouse. Внутри кластера тенант использует `platform-postgres`
(`postgres.platform:5432`), наружный адрес в контракт не входит.

## SSO (Keycloak)

Вход в UI платформы через Keycloak (OIDC), realm `platform`, а не мастер-паролями. Namespace
`keycloak`, NodePort `:30040` (в kind `localhost:14040`), свой Postgres (`deploy/keycloak`).
Хостнейм динамический (`KC_HOSTNAME_STRICT=false`): issuer берётся из Host запроса, поэтому
браузер и поды в кластере видят один и тот же issuer `<HOST>:30040`.

Клиенты (confidential, redirect URI под каждый UI) и группы создаёт `make keycloak`
(`scripts/keycloak.sh`) через Admin REST, идемпотентно. Client secret'ы заранее генерирует
`make secret` (`keycloak/oidc`) — они стабильны и лежат в бэкапе на хосте, поэтому SSO не
перевыпускается после переустановки k3s.

| Клиент    | Redirect URI                       | Secret (keycloak/oidc)   | Доступ                      |
|-----------|------------------------------------|--------------------------|-----------------------------|
| `argocd`  | `$ARGOCD_URL/auth/callback`        | `ARGOCD_CLIENT_SECRET`   | `admins`/`viewers` по ролям |
| `grafana` | `$GRAFANA_URL/login/generic_oauth` | `GRAFANA_CLIENT_SECRET`  | `admins`/`viewers` по ролям |
| `litellm` | `$LITELLM_URL/sso/callback`        | `LITELLM_CLIENT_SECRET`  | вход есть у всех            |
| `langfuse`| `$LANGFUSE_URL/api/auth/callback/keycloak` | `LANGFUSE_CLIENT_SECRET` | вход по email (роли — внутри Langfuse) |

Группы: `admins` (admin) и `viewers` (read-only). Пользователь `pauel`
(`pauel@llm-platform.io`) — в `admins`, пароль `make keycloak-password`.

- Argo CD: generic OIDC в `configs.cm` (Dex выключен), маппинг `groups` → роль в
  `configs.rbac`. `make keycloak` кладёт client secret в `argocd-secret`
  (`oidc.Keycloak.clientSecret`) на каждом запуске — helm пересоздаёт секрет при `make argocd`.
- Grafana: `auth.generic_oauth`, `role_attribute_path` из claim `groups` (admin/Viewer),
  client secret через `envFrom` (`GF_AUTH_GENERIC_OAUTH_CLIENT_SECRET`).
- LiteLLM: SSO UI через env `GENERIC_*` и `PROXY_BASE_URL` (redirect `/sso/callback`),
  `PROXY_ADMIN_ID=pauel@llm-platform.io`.
- Langfuse: SSO через `AUTH_KEYCLOAK_*` (блок `auth.providers.keycloak` чарта), redirect
  `/api/auth/callback/keycloak`. `signUpDisabled=false` обязателен: `AUTH_DISABLE_SIGNUP=true`
  блокирует и SSO (первый вход создаёт аккаунт). Локальный `admin` остаётся: `make tenant`
  ходит в Langfuse по паролю (credentials), отключать username/password нельзя. Роли
  `admins`/`viewers` из Keycloak не маппятся — доступ внутри Langfuse даётся на уровне
  org/проекта, по email.

Prometheus, ClickHouse и Postgres — backend'ы, не OIDC-цели. n8n и Dify тоже не подключены к
Keycloak: OIDC-SSO у обоих — Enterprise (n8n дополнительно требует HTTPS), в community-редакции
его нет. Вход у них — по локальному аккаунту, создаваемому при первом открытии UI.

В kind SSO не работает: `keycloakUrl`/issuer — `http://localhost:14040`, а подам внутри
кластера `localhost` недоступен (это их собственный loopback). Ограничение только локальной
разработки; в k3s используется LAN-адрес хоста, достижимый и из подов.

## Данные и переустановка k3s

`/srv/llm-platform` на хосте вне каталогов k3s, `k3s-uninstall` его не трогает:

- `volumes/` — `default-local-storage-path` k3s (флаг в `make k3s-install`, для старой установки
  `make k3s-storage`). StorageClass `platform` (Application `storage`, sync-wave -2): тот же
  local-path, `pathPattern: <ns>/<pvc>/` и `Retain`. PVC с тем же именем после переустановки
  получает тот же каталог с данными.
- `secrets/secrets.json` — бэкап секретов платформы: Opaque в `llm`, `langfuse`, `monitoring`,
  `platform`, `keycloak`, `n8n` и `dify` без метки `app.kubernetes.io/instance` (те создают чарты). Пишется по ssh в конце `make secret`,
  `tenant`, `tenant-delete`, `grafana-token`; `make secret` в начале создаёт из него секреты,
  которых нет в кластере, и только потом генерирует недостающие. Без него тома бесполезны:
  пароли Postgres заданы при инициализации, данные Langfuse зашифрованы `encryption-key`.

Не переживают переустановку: метрики Prometheus (без тома), состояние Argo CD (восстанавливается
из git, пароль admin новый), `platform-llm`, `platform-clickhouse` и `platform-postgres` в
namespace тенантов (`make tenant` копирует заново).

## Секреты

В git секретов нет. `make secret` (`scripts/platform-secrets.sh`) создаёт их один раз,
существующие не перезаписывает, после переустановки k3s берёт из бэкапа на хосте. Ключ
DeepSeek берётся из `DEEPSEEK_API_KEY` и обновляется при каждом запуске.

- `llm/deepseek`, `llm/litellm` (master key, пароль Postgres);
- `langfuse/*`: ключи приложения, headless init (org `llm-platform`, проект `platform`,
  пользователь `admin@llm-platform.local`), пароли Postgres, Redis, S3, ClickHouse;
- `llm/langfuse-api`: ключи проекта `platform` для глобального колбэка LiteLLM. Туда идут
  вызовы ключей без `metadata.logging`, например master key;
- `platform/clickhouse-users`: пароли пользователей общего ClickHouse, ключ = имя; новые
  ключи дописываются, существующие не меняются;
- `platform/clickhouse-auth`: копия пароля `clickhouse` из `langfuse/langfuse-clickhouse-auth`
  (тот нужен чарту Langfuse), `make secret` сверяет копию с источником при каждом запуске;
- `platform/postgres`: суперпользователь общего Postgres тенантов, пароли ролей тенантов — в
  `llm/tenant-<name>`;
- `monitoring/grafana-admin`, `monitoring/grafana-clickhouse` (пароль `grafana_ro`),
  `monitoring/grafana-token-<p>`;
- `keycloak/keycloak`: bootstrap admin master-realm (`admin`) и пароль его Postgres;
- `keycloak/oidc`: client secret'ы OIDC (`ARGOCD_CLIENT_SECRET`, `GRAFANA_CLIENT_SECRET`,
  `LITELLM_CLIENT_SECRET`, `LANGFUSE_CLIENT_SECRET`) и пароль SSO-пользователя `PAUEL_PASSWORD` —
  источник для клиентов и потребителей;
- `monitoring/grafana-keycloak`: `GF_AUTH_GENERIC_OAUTH_CLIENT_SECRET` (из `keycloak/oidc`),
  читает Grafana через `envFrom`;
- `llm/litellm-sso`: `GENERIC_*`, `PROXY_BASE_URL`, `PROXY_ADMIN_ID` для SSO UI LiteLLM
  (из `keycloak/oidc` и адресов SSO);
- `langfuse/langfuse-sso`: `LANGFUSE_CLIENT_SECRET` (из `keycloak/oidc`) для SSO Langfuse,
  читает `langfuse-web` через `secretKeyRef` чарта;
- `n8n/n8n`: пароль Postgres, `N8N_ENCRYPTION_KEY` (шифрует credentials) и
  `N8N_USER_MANAGEMENT_JWT_SECRET`;
- `dify/dify`: `SECRET_KEY` (сессии/шифрование в БД), `INNER_API_KEY` (внутренние вызовы
  api/worker) и пароли его Postgres/Redis. В отличие от остальных, chart Dify берёт их
  литералом из root-app (`make root` подставляет значения из этого секрета), а не через
  `secretKeyRef` — chart не поддерживает `existingSecret`;
- `llm/tenant-<name>`: ключи тенанта (virtual key, id и API-ключи проекта Langfuse, пароль
  роли Postgres), источник для `platform-llm` и `platform-postgres`.

## make tenant

`scripts/tenant.sh` работает снаружи кластера через NodePort: LiteLLM (master key) и Langfuse
(пользователь init) по адресам `LITELLM_URL` и `LANGFUSE_URL`, которые задаёт make по
`TARGET`.

1. Если есть Secret `llm/tenant-<name>`, проект Langfuse не трогается; ключ LiteLLM
   перевыпускается только когда токена из секрета нет в БД LiteLLM (`/key/info?key=<token>` —
   404, бывает после пересоздания Postgres LiteLLM), иначе модели ключа сверяются с `MODELS` и
   обновляются при расхождении (бюджет не трогается — для него `make llm-budget`). Затем
   копируются `platform-llm` и `platform-postgres`. Так `make tenant` идемпотентна, чинит
   потерянные ключи и держит модели ключа в заявленном состоянии.
2. Иначе вход в Langfuse (`GET /api/auth/csrf`, `POST /api/auth/callback/credentials`) и
   tRPC `projects.create` и `projectApiKeys.create`.
3. LiteLLM `POST /key/generate` с `key_alias`, `models`, `max_budget`, `budget_duration` и
   `metadata.logging`.
4. Ключи сохраняются в `llm/tenant-<name>`, затем пишется `platform-llm`.
5. Роль и БД `<name>` в общем Postgres (идемпотентно, пароль роли — из `llm/tenant-<name>`),
   затем пишется `platform-postgres`.

Если шаги 2–4 падают, созданные проект и ключ удаляются, и повторный запуск начинает заново.

Org API keys и `POST /api/public/projects` в OSS-версии Langfuse недоступны, поэтому проекты
создаются через tRPC — внутренний API UI. Он может поменяться между версиями: версия chart
Langfuse зафиксирована, скрипт проверяет ответы и падает с понятной ошибкой. После обновления
Langfuse прогнать `make tenant` на тестовом тенанте.

## make tenant-delete

`scripts/tenant-delete.sh` обратна `make tenant` и работает с теми же адресами. Без
`CONFIRM=<name>` только печатает, что будет удалено.

1. LiteLLM `POST /key/delete` с ключом из `llm/tenant-<name>`.
2. Вход в Langfuse и tRPC `projects.delete`. Langfuse помечает проект удалённым, его трейсы
   стирает worker асинхронно.
3. БД и роль `<name>` в общем Postgres: `DROP DATABASE ... WITH (FORCE)` и `DROP ROLE`.
4. Namespace тенанта удаляется целиком. Если это namespace платформы, удаляются только
   `platform-llm`, `platform-clickhouse` и `platform-postgres`; если его делят несколько
   тенантов, он не трогается: `platform-llm` в нём один на всех.
5. Secret `llm/tenant-<name>`.

После шагов 1–3 их поле (`LLM_API_KEY`, `LANGFUSE_PROJECT_ID`, `POSTGRES_PASSWORD`) удаляется
из `llm/tenant-<name>`, поэтому повторный запуск после сбоя продолжает с невыполненного шага.
Application тенанта в Argo CD скрипт не трогает.

## Остановка и возобновление проекта

Проект = namespace: имя проекта совпадает с именем namespace и именем его root-Application в
Argo CD (например, `agent-deploy-lab`). `make stop tenant=<name>` выключает auto-sync у всех
записей проекта — root и листья, match по `destination.namespace == name` или
`metadata.name == name` — и гасит ворклоады (Rollout/Deployment/StatefulSet) в namespace в 0.
`make start tenant=<name>` возвращает auto-sync, и Argo CD поднимает реплики из git.

PVC и данные тенанта (общие Postgres/ClickHouse) не трогаются: scale ≠ delete, при возобновлении
проект продолжает как работал. Механизм годится и для ресурсов платформы (`tenant=langfuse`),
но там нужно паузить ещё root `llm-platform`, поэтому штатно им пользуются только для проектов.
