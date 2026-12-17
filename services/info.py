"""User help, official support and honest product information."""
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from keyboards.inline import menu_button
from services.i18n import tr, language
from services import visual, commerce_docs, stars_live
from html import escape

SUPPORT_URL = "https://t.me/NordKeySupport"
HAPP_URL = "https://happ.info/"
PLATFORMS = {
    "android": ("Android", "🤖"),
    "ios": ("iOS / iPadOS", "📱"),
    "windows": ("Windows", "💻"),
    "macos": ("macOS", "🍏"),
}

def heading(ru, en):
    return "<b>NORDKEY</b>  /  " + tr(ru,en)

def button(ru, en, data):
    return InlineKeyboardButton(text=tr(ru,en), callback_data=data)

def support_button():
    return InlineKeyboardButton(text=tr("💬 Написать в поддержку","💬 Contact support"),url=SUPPORT_URL)

def install_button():
    return InlineKeyboardButton(text=tr("Скачать Happ","Download Happ"),url=HAPP_URL)

def plan_button():
    return button("🔑 Получить VPN-ключ","🔑 Get VPN key","vpn:key")

def markup(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[*rows,[menu_button()]])

def screen(section):
    docs=commerce_docs.load() if section in {"documents","rules","privacy"} else None
    if docs and section=="documents":
        return heading("Документы","Documents")+tr("\n\nУсловия продажи и политика конфиденциальности NordKey.",
                "\n\nNordKey terms of sale and privacy policy."),markup(
                [button("Условия продажи","Terms of sale","menu:rules")],
                [button("Политика конфиденциальности","Privacy policy","menu:privacy")],[support_button()])
    if docs and section in {"rules","privacy"}:
        h=heading("Условия продажи","Terms of sale") if section=="rules" else heading("Политика конфиденциальности","Privacy policy")
        return h+"\n\n"+escape(docs.terms if section=="rules" else docs.privacy)+"\n\n<i>Версия: "+docs.digest[:12]+"</i>",markup([button("‹ Документы","‹ Documents","menu:documents")],[button("‹ Тарифы","‹ Plans","tariff:list")],[support_button()])
    if section == "help":
        text = heading("Помощь","Help") + tr(
            "\n\n<b>Подключение NordKey</b>\n\nВыбери свою платформу. Для работы нужен активный тариф и приложение с поддержкой VLESS + REALITY.",
            "\n\n<b>Connect to NordKey</b>\n\nChoose your platform. You need an active plan and an app that supports VLESS + REALITY.")
        kb=markup(
            [InlineKeyboardButton(text=f"{PLATFORMS[p][1]} {PLATFORMS[p][0]}",callback_data=f"help:{p}") for p in ("android","ios")],
            [InlineKeyboardButton(text=f"{PLATFORMS[p][1]} {PLATFORMS[p][0]}",callback_data=f"help:{p}") for p in ("windows","macos")],
            [button("Не работает VPN?","VPN not working?","help:faq")],
            [support_button()])
    elif section == "support":
        text=heading("Поддержка","Support")+tr(
            "\n\n<b>Нужна помощь?</b>\n\nНапиши нам в официальный аккаунт @NordKeySupport. Поможем с подключением, подпиской и настройкой VPN.\n\n"
            "<blockquote>Укажи Telegram ID из профиля, модель устройства, ОС и опиши ошибку. При необходимости приложи скриншот без персональных данных.</blockquote>\n\n"
            "<i>Никогда не отправляй VPN-ключи, пароли, коды входа или платёжные данные — даже в поддержку.</i>",
            "\n\n<b>Need a hand?</b>\n\nContact our official account @NordKeySupport for help with connection, subscription or VPN setup.\n\n"
            "<blockquote>Include your Telegram ID from Profile, device model, OS and a description of the issue. If needed, attach a screenshot with private information removed.</blockquote>\n\n"
            "<i>Never send VPN keys, passwords, login codes or payment information — even to support.</i>")
        kb=markup([support_button()],[button("Инструкции","Setup guides","menu:help")])
    elif section == "language":
        active=language.get()
        text=heading("Язык","Language")+tr(
            "\n\nВыбери язык интерфейса. Настройка сохранится после перезапуска.",
            "\n\nChoose your interface language. Your selection is saved across restarts.")
        kb=markup([InlineKeyboardButton(text=("✓ " if active=="ru" else "")+"🇷🇺 Русский",callback_data="lang:set:ru")],
                  [InlineKeyboardButton(text=("✓ " if active=="en" else "")+"🇬🇧 English",callback_data="lang:set:en")])
    elif section == "about":
        text=("<b>NORDKEY</b>  "+visual.icon("welcome")+"\n"+
              tr("<i>Твой интернет. Твои правила.</i>","<i>Your internet. Your rules.</i>")+"\n\n"+
              tr("NordKey — VPN на базе VLESS + REALITY. Управляй своим доступом прямо в Telegram.",
                 "NordKey is a VPN based on VLESS + REALITY. Manage your access directly in Telegram.")+
              "\n\n<b>"+tr("Возможности","Features")+"</b>\n"+
              visual.icon("shield")+" "+tr("Защищённое VPN-подключение","Encrypted VPN connection")+"\n"+
              visual.icon("globe")+" "+tr("Выбор доступных локаций","Choose available locations")+"\n"+
              visual.icon("key")+" "+tr("Ключ для совместимых приложений","Key for compatible apps")+"\n"+
              visual.icon("support")+" "+tr("Поддержка @NordKeySupport","Support @NordKeySupport")+"\n\n"+
              "<blockquote>"+visual.icon("start")+" "+tr("<b>START — пробный доступ</b>","<b>START — trial access</b>")+
              "\n"+tr("30 дней · 10 ГБ · 1 IP","30 days · 10 GB · 1 IP")+"</blockquote>\n\n"+
              (tr("<i>NordKey · 3.2\nОплата подписок через Telegram Stars.</i>",
                  "<i>NordKey · 3.2\nSubscription payments via Telegram Stars.</i>") if stars_live.public_configured() else
               tr("<i>NordKey · 3.2\nПредрелиз. Онлайн-оплата недоступна.</i>",
                  "<i>NordKey · 3.2\nPre-release. Online payments unavailable.</i>")))
        kb=markup([button("Тарифы","Plans","tariff:list"),button("Помощь","Help","menu:help")],
                  [button("Документы сервиса","Service documents","menu:documents")],[support_button()])
    elif section=="documents":
        text=heading("Документы","Documents")+tr(
            "\n\nNordKey работает в предрелизном режиме. Здесь — актуальные сведения о тестовом доступе и данных бота. Полные документы будут подготовлены к коммерческому запуску.",
            "\n\nNordKey is in pre-release. Here is information about test access and the bot's data. Full documents will be prepared for commercial launch.")
        kb=markup([button("Правила тестового доступа","Test access rules","menu:rules")],
                  [button("Обработка данных","Data handling","menu:privacy")],
                  [button("‹ О NordKey","‹ About NordKey","menu:about")])
    elif section=="rules":
        text=heading("Правила тестового доступа","Test access rules")+tr(
            "\n\n• START можно активировать один раз: 30 дней и 10 ГБ.\n"
            "• У платных тарифов лимиты и срок указаны на экране покупки. Сейчас онлайн-оплаты нет: списания производятся только с имеющегося внутреннего баланса.\n"
            "• Не передавай ключ другим людям. Лимит одновременных IP не равен числу устройств.\n"
            "• Доступ зависит от активной подписки, лимитов и доступности панели. При смене локации старый ключ отключается.\n"
            "• Не используй сервис для вредоносных действий, спама или несанкционированного доступа.\n\n"
            "<i>Это информация о тестовом режиме, не публичная оферта. Вопросы — в поддержку.</i>",
            "\n\n• START can be activated once: 30 days and 10 GB.\n"
            "• Paid plan limits and duration are shown on the purchase screen. Online payment is unavailable; purchases only debit an existing internal balance.\n"
            "• Do not share your key. Simultaneous IP limits are not device counts.\n"
            "• Access depends on your subscription, limits and panel availability. Switching locations disables the previous key.\n"
            "• Do not use the service for harmful activities, spam or unauthorized access.\n\n"
            "<i>Test-mode information, not a public offer. Contact support with questions.</i>")
        kb=markup([button("‹ Документы","‹ Documents","menu:documents")],[support_button()])
    elif section=="privacy":
        text=heading("Обработка данных","Data handling")+tr(
            "\n\nДля работы бота хранятся Telegram ID, имя и имя пользователя (если доступны), язык, подписки, внутренний баланс, операции, промокоды и приглашения.\n\n"
            "Для выдачи доступа используются идентификаторы VPN-клиентов, выбранная панель, срок и лимиты; панель предоставляет счётчики трафика. Резервные копии содержат данные базы.\n\n"
            "Данные об обработке трафика и журналы зависят также от настроек VPN-панели, хостинга и сторонних приложений. Бот не подтверждает полное отсутствие логов.\n\n"
            "По вопросам своих данных напиши @NordKeySupport. Не отправляй ключи и пароли. Политика конфиденциальности дорабатывается перед запуском.",
            "\n\nThe bot stores Telegram ID, name and username (when available), language, subscriptions, internal balance, transactions, promo codes and referrals.\n\n"
            "Access provisioning uses VPN client identifiers, selected panel, expiry and limits; the panel provides traffic counters. Backups contain database information.\n\n"
            "Traffic processing and logs also depend on VPN panel, hosting and third-party app settings. The bot does not verify a no-logs claim.\n\n"
            "For questions about your data, contact @NordKeySupport. Never send keys or passwords. The privacy policy is being finalized before launch.")
        kb=markup([button("‹ Документы","‹ Documents","menu:documents")],[support_button()])
    else:
        raise ValueError("Unknown screen")
    return text,kb

def help_detail(topic):
    if topic == "faq":
        text=heading("Диагностика","Troubleshooting")+tr(
            "\n\n<b>Если VPN не подключается</b>\n\n1. Проверь срок подписки в разделе «Моя подписка».\n"
            "2. Проверь, что используешь ключ выбранного сервера; после смены локации нужен новый ключ.\n"
            "3. Отключи другой VPN или конфликтующий прокси.\n4. Обнови клиент, заново импортируй ключ, проверь интернет и дату устройства.\n"
            "5. Для START проверь остаток трафика. Если лимит IP исчерпан, отключи лишние подключения.\n\n"
            "Не помогло? Напиши в поддержку. Не отправляй ключ или пароли.",
            "\n\n<b>If VPN will not connect</b>\n\n1. Check your subscription expiry in My subscription.\n"
            "2. Make sure your key matches the selected server; switching locations requires a new key.\n"
            "3. Disconnect other VPNs or conflicting proxies.\n4. Update the app, import the key again, check your internet and device date.\n"
            "5. For START, check remaining traffic. If the IP limit is reached, disconnect extra connections.\n\n"
            "Still having trouble? Contact support. Never share keys or passwords.")
        return text,markup([support_button()],[button("‹ Инструкции","‹ Setup guides","menu:help")])
    if topic not in PLATFORMS:
        return None
    name=PLATFORMS[topic][0]
    install={
        "android": ("Установи Happ из Google Play или APK с официального сайта.","Install Happ from Google Play or the APK from its official site."),
        "ios": ("Установи Happ через ссылку App Store на официальном сайте.","Install Happ using the App Store link on its official site."),
        "windows": ("Скачай Windows-версию Happ с официального сайта и установи её.","Download the Windows version of Happ from its official site and install it."),
        "macos": ("Скачай версию Happ для macOS с официального сайта и установи её.","Download and install the macOS version of Happ from its official site."),
    }[topic]
    connect=tr("Нажми подключение и разреши VPN-конфигурацию, если система попросит.",
               "Connect and allow the VPN configuration if your system prompts you.") if topic in ("android","ios") else tr(
               "Выбери импортированный сервер и включи подключение. Если нужен VPN для всего устройства, выбери TUN/VPN-режим при его наличии и разреши необходимые системные запросы.",
               "Select the imported server and connect. For whole-device VPN, choose TUN/VPN mode if available and approve the necessary system prompts.")
    text=heading("Помощь","Help")+f"\n\n<b>{name}</b>\n\n"+tr("1. ","1. ")+tr(*install)+tr(
        "\n\n2. В NordKey открой «Моя подписка» → «Получить VPN-ключ». Скопируй ссылку.\n\n"
        "3. Открой Happ, нажми «+» или пункт импорта и выбери вставку из буфера обмена.\n\n4. ",
        "\n\n2. In NordKey, open My subscription → Get VPN key. Copy the link.\n\n"
        "3. Open Happ, tap + or the import option, then choose Paste from Clipboard.\n\n4. ")+connect+tr(
        "\n\n<i>Названия кнопок могут отличаться в разных версиях приложения. Никому не передавай свой ключ.</i>",
        "\n\n<i>Button names may differ between app versions. Never share your key.</i>")
    return text,markup([install_button()],[plan_button()],[button("Не работает VPN?","VPN not working?","help:faq")],
                       [button("‹ Инструкции","‹ Setup guides","menu:help")])
