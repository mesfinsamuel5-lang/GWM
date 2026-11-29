# GWM Wallet (web app)

Standard-library Python backend + plain HTML/JS frontend. No installs needed.

## Run
    ADMIN_TOKEN=choose-a-long-secret SUPPORT_CHAT_URL=https://t.me/your_support python3 app.py
    # customers:  http://localhost:8000      admin review: http://localhost:8000/admin
    python3 -m unittest test_api test_wallet   # run tests

## What it does
- Register by phone (+ SMS code). One profile per phone number (database-enforced).
- KYC: customer uploads National ID photo, mother's name and a drawn signature through a private form; admin approves/rejects at /admin. Money features need approved KYC.
- Deposit: customer picks a bank/TeleBirr and amount, a request is created and the support chat opens with a prefilled message. Admin credits the wallet only after confirming the money arrived.
- Send money: 1% fee. Part of the fee pays referral bonuses up the inviter chain (L1 20%, L2 10%, L3 5%, L4 2.5%, L5 1.25% of the fee).
- Referral link: `/?ref=CODE`.
- Daily tasks (invite a friend, deposit, send money): small fixed reward (`TASK_REWARD`, default 1 Birr), paid only from fee income already earned, once per task per day.

## Settings (environment variables)
ADMIN_TOKEN, SUPPORT_CHAT_URL, DEV_MODE (set 0 in production), TASK_REWARD, GWM_DB, GWM_KYC_DIR, PORT

## Before real customers (not done yet)
1. SMS provider for the OTP (see TODO in `h_otp`); set DEV_MODE=0.
2. HTTPS (put behind nginx/Caddy), a production database, backups.
3. Encrypt KYC files at rest and restrict who can open /admin.
4. Licensing: operating a wallet/holding customers' money in Ethiopia needs approval from the National Bank of Ethiopia (or partnering with a licensed provider). Get legal advice first.
5. Bank logos: text badges are used; only add official logos with each bank's permission.
