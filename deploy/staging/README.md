# Тестовый Edging Hub на VPS

`main` продолжает развертываться отдельным pull-деплоем на порту 18764. Стенд обслуживает одну одобренную сборку на внутреннем адресе Docker 172.30.250.2:8764. Своё состояние, контейнеры, профиль и логическая сеть находятся в отдельных каталогах. Подмена серверного профиля копией рабочего не нужна.

## Установка стенда

На Ubuntu 24.04 нужны Docker Engine 28 или новее с bridge-сетями и Buildx, nftables, Python 3.12 и 8 ГиБ выделяемого дискового пространства. Правила изоляции предполагают, что интернет доступен через `eth0`. Проверьте этот интерфейс и свободный диапазон 172.30.250.0/28. Контейнеру доступны внешние IPv4-адреса для загрузки Telegram и Handy. Адреса хоста, других Docker-сетей, локальных подсетей и IPv6 закрыты.

Из проверенного checkout установить доверенный контроллер и его юниты:

```sh
sudo install -d -m 0755 /usr/local/lib/edging-hub-preview
sudo install -d -m 0700 /etc/edging-hub-preview
sudo install -m 0644 deploy/staging/{preview.py,runtime.py,Containerfile,isolation.nft} /usr/local/lib/edging-hub-preview/
sudo install -m 0644 deploy/pull-cd/{staging.py,pull_release.py} deploy/adapter.py /usr/local/lib/edging-hub-preview/
sudo install -m 0644 deploy/staging/{edging-hub-preview.service,edging-hub-preview.timer,var-lib-edging_preview.mount} /etc/systemd/system/
sudo install -m 0600 deploy/staging/project.example.json /etc/edging-hub-preview/project.json
sudo install -m 0600 /path/to/private/github-token /etc/edging-hub-preview/github-token
sudo install -d -m 0700 /var/lib/edging_preview
sudo sh -ec 'test ! -e "$1" && umask 077 && fallocate -l 8G "$1" && mkfs.ext4 -q -m 5 "$1"' sh /etc/edging-hub-preview/preview.ext4
sudo systemctl daemon-reload
```

Токен нужен контроллеру для чтения PR, запусков и артефактов GitHub. Он лежит в локальном credential-файле systemd. Сборка, миграция и запуск контейнера используют только проверенный набор колёс и свой профиль. Каталог профилей и распаковки ограничен отдельной файловой системой. После допуска остаются текущий и предыдущий профили. Стенд запускается после восстановления правила nft на каждом старте. После первой успешной проверки включить `sudo systemctl enable --now edging-hub-preview.timer`. Чтобы остановить опрос, отключить этот таймер. Прежний контейнер стенда продолжит обслуживать принятый SHA.

## Развёртывание PR

1. В GitHub открыть Actions → Prepare staging → Run workflow и оставить ветку `main`.
2. Ввести номер открытого PR и полный SHA его вершины. После новых коммитов использовать новый SHA.
3. После зелёного запуска таймер возьмёт артефакт. Активную или приостановленную игру можно закончить, после этого следующий опрос переключит стенд.
4. Сверить поле `revision` в `GET /api/health` доверенного HTTPS-входа. Первый админ активируется одноразовым кодом из тестового профиля, текущий относительный путь к которому указан номером запуска в `/var/lib/edging_preview/state.json`. Код выдаётся локально на VPS через защищённый канал.
5. Если новый процесс не отвечает или версия PR больше не актуальна, открывается прежняя сборка на её исходных данных. Для новой попытки заново запустить Prepare staging с актуальным SHA.

## Домашний HTTPS

Для внешнего имени задать `public_origin` стенда. Для рабочего сервиса указать `EDGING_HUB_PUBLIC_ORIGIN` через drop-in его systemd-юнита. В обоих случаях конфигурация содержит полный HTTPS-origin, например `https://test.example.org`. Доверенный прокси на VPS сохраняет Host и передаёт схему HTTPS. У прода и стенда разные имена, поэтому cookie выдаются каждому хосту отдельно. HTTP на loopback остаётся доступен прежнему SSH-туннелю прода. Стенд подключается только к приватному bridge без публикации порта. Из браузера пользуйтесь выделенным HTTPS-именем стенда.

Для браузера в домашней сети локальный DNS выдаёт LAN-адрес защищённого входа. Прокси на VPS принимает TLS через постоянный туннель с роутера. Публичный DNS используется для выпуска сертификата через DNS-01. Само приложение слушает входящие запросы через туннель в доме. Рабочие имена, параметры домашней сети и ключи остаются в приватном окружении.

## Проверка после установки

Сравните `revision` на стенде с SHA открытого PR и `revision` рабочего экземпляра с последним успешным релизом `main`. Когда health запущенного контейнера перестаёт отвечать во время восстановления, таймер сохраняет контейнер до проверки. Состояние таймера и профиль текущей сборки можно сверить через `systemctl status edging-hub-preview.timer`, `journalctl -u edging-hub-preview.service` и `/var/lib/edging_preview/state.json`.
