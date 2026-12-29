Remote: GitHub (пока не задан)

Чтобы подключить репо и запушить, выполни:

    cd <путь-к-проекту>
    git remote add origin git@github.com:<USER>/zeus-urait-authfix.git
    # или через HTTPS:
    # git remote add origin https://github.com/<USER>/zeus-urait-authfix.git
    git push -u origin main

Если приватный — настрой SSH-ключ или PAT заранее.

Быстрый способ создать пустое репо и скопировать URL:
    gh repo create zeus-urait-authfix --private --source=. --remote=origin --push
