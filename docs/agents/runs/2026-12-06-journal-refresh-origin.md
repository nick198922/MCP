**Крок:** p, standing-improvements, пункт 574 (розробник → критик C). Інші картки власника заблоковані часом або даними: черга плейбуку порожня, x-traders і profit-search без нових даних, structural-edges 8f/8k/8l чекають дати, depth-картка в чужій гілці.

**Результат:**
• `POST /journal/refresh` перевіряє походження на сервері: чужий Origin/Referer або `Sec-Fetch-Site` не same-origin/none → 403, оновлення не стартує.
• `Origin: null` вважається відсутнім (сторінки йдуть з `no-referrer`), кнопка «Оновити угоди» працює; запити без заголовків (curl по loopback) проходять.
• Тести на справжньому обробнику падають на старому коді (4 крос-сайтові варіанти → 303).
• `make lint` чисто, `make test`: 12950 passed, 3 skipped.

**Критик:** approve ([рев'ю](../../reviews/2026-12-06-journal-refresh-origin.md)). Дві дрібниці (формулювання «друга лінія», тест `same-site`) виправлено.

**Далі:** `owner`. Нове: пункт 575 у standing-improvements: DNS rebinding на loopback (`access()` не перевіряє `Host`), medium, існувало до цієї зміни.
