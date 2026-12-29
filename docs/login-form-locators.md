# Устойчивые локаторы формы входа

Фикс бага сервиса **Zeus Factory** (`/var/www/zeus_factory/urait_web_downloader/zeus_factory.py`), из-за которого не работала авторизация на https://urait.ru и скачивание книг падало на стадии логина.

## Что случилось

Сайт urait.ru сменил разметку страницы `/login`: плейсхолдер поля e-mail изменился с
`"Введите эл. почту"` на `"Введите логин"`. Selenium-стратегия worker-а искала именно
старый плейсхолдер и через 30 с валилась в `TimeoutException`:

```
File ".../zeus_factory.py", line 407, in zeus_worker
  wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, "input[placeholder='Введите эл. почту']")))
```

Актуальная разметка после рендера (HTML, получен Selenium):

```html
<input id="auth-email"    type="text"     placeholder="Введите логин" ... />
<input id="auth-password" type="password" placeholder="Введите пароль" ... />
<button class="...p-button-primary w-full" aria-label="Войти">...</button>
```

Старая прагма «найти поле по placeholder-у» в любом случае рискованная: при следующей смене DOM всё повторится.

## Что сделано

- Бэкап исходного `zeus_factory.py` → `zeus_factory.py.bak.YYYYMMDD-HHMMSS`.
- Хрупкий селектор заменён на **стабильный + цепочку фоллбэков**:
  1. `input#auth-email` / `input#auth-password` / `button[aria-label='Войти']` — якоря по id/aria-атрибутам.
  2. Затем фоллбэки на `autocomplete='email'`, `type='email'/'password'`, старые плейсхолдеры.
  3. Кнопка «Войти» — сначала через XPATH по тексту, потом через `aria-label`.
- Проверка успешного входа тоже сделана отказоустойчивой: ждём один из признаков вошедшего (`.user_name`, `header [data-test='user-info']`, ссылка вида `/cabinet`); при таймауте — проверяем, что URL ушёл со страницы `/login` и в DOM больше нет слова «войдите».
- Добавлен общий хелпер `_find_clickable(locators, timeout=8)`: перебирает селекторы по очереди и логирует, какой именно сработал — упрощает будущую диагностику.

## Diff (концептуально)

```diff
- driver.get("https://urait.ru/login"  )
- wait.until(...("input[placeholder='Введите эл. почту']")).send_keys(login_val)
- wait.until(...("input[placeholder='Введите пароль']")).send_keys(password_val)
- wait.until(...("//button[normalize-space()='Войти']")).click()
- wait.until(EC.presence_of_element_located((By.CLASS_NAME, "user_name")))
+ driver.get("https://urait.ru/login")
+ _find_clickable([
+     (By.ID, "auth-email"),
+     (By.CSS_SELECTOR, "input[autocomplete='email']"),
+     (By.CSS_SELECTOR, "input[type='email']"),
+     (By.CSS_SELECTOR, "input[placeholder='Введите логин']"),
+     (By.CSS_SELECTOR, "input[placeholder='Введите эл. почту']"),
+ ]).send_keys(login_val)
+ _find_clickable([
+     (By.ID, "auth-password"),
+     (By.CSS_SELECTOR, "input[type='password']"),
+     (By.CSS_SELECTOR, "input[placeholder='Введите пароль']"),
+ ]).send_keys(password_val)
+ _find_clickable([
+     (By.XPATH, "//button[normalize-space()='Войти']"),
+     (By.CSS_SELECTOR, "button[aria-label='Войти']"),
+ ]).click()
+ # Ждём признак вошедшего
+ try:
+     WebDriverWait(driver, 30).until(
+         lambda d: d.find_elements(By.CSS_SELECTOR, ".user_name")
+         or d.find_elements(By.CSS_SELECTOR, "header [data-test='user-info']")
+         or d.find_elements(By.CSS_SELECTOR, "a[href*='/cabinet']"))
+ except TimeoutException:
+     WebDriverWait(driver, 30).until(
+         lambda d: "/login" not in d.current_url
+         and "войдите" not in d.page_source.lower())
```

## Как применить этот патч на сервере

```bash
# 1. положить патченный файл рядом
sudo cp zeus_factory.py /var/www/zeus_factory/urait_web_downloader/zeus_factory.py

# 2. рестартовать сервис
sudo systemctl restart zeus

# 3. проверить
journalctl -u zeus -n 40 --no-pager
ss -tlnp | grep ':5000'
```

## Что я НЕ менял (на будущее)

- **Кэш сессии**. Сейчас логин происходит на каждую задачу. Можно сохранять cookies (или `ebs_session`) и использовать `requests`-бэкенд для скачивания SVG, но это уже отдельная задача.
- **`a#viewer__header__title` / `span[data-bind*='page_total_count']` / `body_class = ... content-...`** — эти селекторы тоже привязаны к DOM страницы книги. Если urait.ru их переименует — добавить в `_find_clickable` аналогичные фоллбэки.
- **`app.secret_key = os.urandom(24)`** — теряется при рестарте. Если будет жалоба «потерялись задачи» → задать фиксированный ключ из `.env`.
- **Логи `k_U_login`, сетевые таймауты Selenium**: при пустой голове Chrome иногда подвисает — стоит добавить watchdog.

## Push на GitHub

См. `REMOTE_SETUP.md`.
