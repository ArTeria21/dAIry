# dAIry deploy update

Краткая инструкция для обновления production-деплоя на сервере без потери базы.
Подробности о настройках — в [README.md](README.md).

## Что важно сохранить

- SQLite-базы и файлы бота в `data/`: `enrichment.sqlite3`, `embeddings.sqlite3`, `reviews.sqlite3`, `review_images/`.
- Production-настройки: `.env`.
- Docker volume `layer3-analysis-cache` хранит cache веб-аналитики (только профиль `web`). Его можно пересоздать, но при обычном обновлении удалять не нужно.

Не запускайте при обычном обновлении:

```bash
docker compose down -v
docker volume prune
```

Эти команды могут удалить Docker volumes.

## 0. Определите вариант деплоя

| Вариант | Что запускается | Что нужно в `.env` |
| --- | --- | --- |
| Только бот (по умолчанию) | `dairy-bot` | ничего дополнительно |
| Бот + web-интерфейс | `dairy-bot`, `layer3-backend`, `layer3-frontend` | web-настройки из README; команды с `--profile web` |
| Git remote over SSH | как выше + SSH-ключ в `dairy-bot` | `GIT_ENABLED=true`, `COMPOSE_FILE=docker-compose.yml:docker-compose.git-ssh.yml`, `SSH_KEY_PATH=...` |

**Важно при обновлении со старых версий.** Раньше `docker-compose.yml` всегда монтировал SSH-ключ.
Теперь ключ монтируется только через override `docker-compose.git-ssh.yml`. Если журнал синхронизируется
с Git remote по SSH, добавьте `COMPOSE_FILE` и `SSH_KEY_PATH` в `.env` **до** пересборки — иначе бот
стартует без ключа, не сможет синхронизироваться с remote и будет отказываться сохранять записи.
Если `GIT_ENABLED=false`, ключ не нужен.

## 1. Перейти в проект

```bash
cd /path/to/dAIry
```

## 2. Подтянуть код

Если изменения уже подтянуты с GitHub, этот шаг можно пропустить.

```bash
git status --short
git pull --ff-only
git log --oneline -5
```

Если `git status --short` показывает локальные изменения, сначала разберитесь с ними и не перезаписывайте их вслепую.

## 3. Сделать бэкап базы

Перед копированием баз остановите всех, кто их открывает: `dairy-bot` и, если запущен, `layer3-backend`.

```bash
TS=$(date +%Y%m%d-%H%M%S)
BACKUP_DIR="$HOME/backups/dairy-deploy-$TS"

mkdir -p "$(dirname "$BACKUP_DIR")"
mkdir -m 700 "$BACKUP_DIR"   # личные данные: каталог доступен только владельцу
docker compose stop dairy-bot
docker compose --profile web stop layer3-backend   # только если используется web
cp -a data "$BACKUP_DIR/data"
cp -a .env "$BACKUP_DIR/.env"
chmod 600 "$BACKUP_DIR/.env"

find "$BACKUP_DIR" -maxdepth 2 -type f
```

В выводе должны быть `.../data/enrichment.sqlite3` и остальные базы из `data/`.

## 4. Проверить итоговую конфигурацию

```bash
docker compose config --quiet
docker compose config --services                 # только бот: dairy-bot
docker compose --profile web config --services   # с web: dairy-bot, layer3-backend, layer3-frontend
docker compose config | grep -c 'target: /tmp/ssh'
```

Последняя команда показывает число SSH-mount'ов в `dairy-bot`: `2` для варианта Git over SSH
(ключ и `known_hosts`), `0` для остальных. Если `COMPOSE_FILE` подключает override, а `SSH_KEY_PATH`
не задан, `docker compose config` завершится ошибкой с подсказкой.

## 5. Пересобрать и поднять новую версию

Только бот:

```bash
docker compose up -d --build dairy-bot
```

Бот + web:

```bash
docker compose --profile web up -d --build
```

Эти команды пересобирают образы и пересоздают контейнеры, но не удаляют `./data` и Docker volumes.

## 6. Проверить сервисы

```bash
docker compose ps
docker compose logs --tail=80 dairy-bot
docker compose --profile web logs --tail=80 layer3-backend layer3-frontend   # только с web
```

Ожидаемо:

- только бот: `dairy-bot` в статусе `Up`; с web — ещё `layer3-backend` и `layer3-frontend`;
- bot пишет `Start polling`; backend (с web) — `Application startup complete`;
- в логах нет traceback или restart loop;
- Git over SSH: в логах нет предупреждения `no SSH key is mounted`, а
  `docker compose exec dairy-bot test -f /tmp/runtime_ssh/github_ed25519 && echo key-ok` печатает `key-ok`.
  Если ключ смонтирован, но не читается пользователем контейнера (uid 1000), контейнер не стартует
  и пишет `Cannot read the mounted SSH key` — поправьте права на файл ключа.

## 7. Проверить HTTP (только с web)

Локально на сервере (порт — `LAYER3_FRONTEND_PORT`, по умолчанию 18080):

```bash
curl -I http://127.0.0.1:18080/
curl -i http://127.0.0.1:18080/api/auth/me
```

Ожидаемо:

- `/` возвращает `200 OK`;
- `/api/auth/me` без cookie возвращает `401 Unauthorized` и JSON `{"detail":"Authentication required"}`.

Если перед фронтендом стоит reverse proxy, те же проверки для публичного адреса:

```bash
curl -I https://journal.example.com/
curl -i https://journal.example.com/api/auth/me
```

## Быстрый откат базы

Используйте только если после обновления стало понятно, что база повреждена или её нужно вернуть к состоянию до деплоя.

```bash
cd /path/to/dAIry
docker compose stop dairy-bot
docker compose --profile web stop layer3-backend   # только если используется web

mv data "data.broken.$(date +%Y%m%d-%H%M%S)"   # прежний комплект целиком, включая *-wal/*-shm
cp -a "$HOME/backups/dairy-deploy-YYYYMMDD-HHMMSS/data" ./data

docker compose up -d dairy-bot            # или: docker compose --profile web up -d
docker compose ps
```

Замените `YYYYMMDD-HHMMSS` на timestamp нужного бэкапа.

## Минимальный чек-лист

1. `cd /path/to/dAIry`
2. `git pull --ff-only`
3. `TS=$(date +%Y%m%d-%H%M%S); BACKUP_DIR="$HOME/backups/dairy-deploy-$TS"; mkdir -p "$(dirname "$BACKUP_DIR")" && mkdir -m 700 "$BACKUP_DIR"`
4. `docker compose stop dairy-bot` (и `layer3-backend`, если используется web)
5. `cp -a data "$BACKUP_DIR/data" && cp -a .env "$BACKUP_DIR/.env" && chmod 600 "$BACKUP_DIR/.env"`
6. `docker compose config --quiet && docker compose config --services`
7. `docker compose up -d --build dairy-bot` (или `docker compose --profile web up -d --build`)
8. `docker compose ps` и `docker compose logs --tail=80 dairy-bot`
