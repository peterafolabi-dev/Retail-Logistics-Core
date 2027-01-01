# 🛒 RedCart: do not pay that price

[![CI](https://github.com/peterafolabi-dev/Retail-Logistics-Core/actions/workflows/ci.yml/badge.svg)](https://github.com/peterafolabi-dev/Retail-Logistics-Core/actions/workflows/ci.yml)
![Django tests](https://img.shields.io/badge/django%20tests-156%20passing-1F8A4C)
![Python](https://img.shields.io/badge/python-3.12-3776AB)
![Next.js](https://img.shields.io/badge/Next.js-15-000000)

An e-commerce platform built solo with **Django + PostgreSQL**, with a **Next.js + TypeScript** storefront, a Groq-powered AI shopping assistant, a Paystack checkout and fraud-aware review moderation.

| | Link |
|---|---|
| Django store | [redcart-ten.vercel.app](https://redcart-ten.vercel.app) (Vercel + Neon Postgres) |
| Next.js storefront | [redcart-storefront.vercel.app](https://redcart-storefront.vercel.app) |
| Payments | Paystack in **test mode**: use Paystack's public test card, no real money moves |

![RedCart storefront](docs/portfolio/redcart.jpg)

## One look on every page

Every page shares one stylesheet (`static/css/shop.css`): shop, cart, checkout, wallet, orders, support and the guides.

![RedCart pages](docs/portfolio/every-page.jpg)

## Bargain with Madam Risi

Every product has a **Price it** button. A 3D market seller asks for the shop price, and you talk her down the way people do in a Nigerian market: *"How much last?"*, *"Abeg, my fine madam"*, *"I am going to another shop"*, or a number.

- **She is rules, not an AI model** (`products/bargain.py`). She keeps a secret lowest price, a mood and a memory. She likes buyers who come up, gets tired of repeated offers, and calls you back the first time you walk away. Only the first time.
- **The secret stays on the server.** The browser is only told her lowest price after the deal, together with your score.
- **Three promises are tested on 1,500 random buyers:** she never sells below her lowest price, never raises a price she already gave, and the price she agrees to is the price in the cart.
- **The agreed price is safe at checkout.** It comes from the session, lasts 24 hours, only holds for the number of pieces agreed, and loses to a cheaper flash sale. Paystack payments are still checked against the server's own total.
- The seller is drawn with three.js in `stall/stall.js`. Rebuild with `npx esbuild stall/stall.js --bundle --minify --format=esm --outfile=static/js/stall.js` after `npm install three`.

**📖 Read the [case study](docs/CASE_STUDY.md)**: the problem, architecture diagrams, how the AI assistant avoids making things up, and the hard parts.

---

## Engineering decisions

The choices I'd want a reviewer to see, and why I made them:

- **One source of truth for money.** The Next.js storefront only *reads* the catalog through a versioned, read-only API (`/products/api/v1/`). Cart, checkout, payments and accounts stay in Django, so there is exactly one place where orders and balances can change.
- **Never trust the browser about payments.** After checkout, the server calls Paystack's `transaction/verify` endpoint with the reference before an order is marked paid. A redirect back to the site proves nothing on its own.
- **No double credits.** Referral rewards are paid into wallets inside a database transaction with `select_for_update()`, so two requests arriving at the same time can't credit the same reward twice. Re-opening a payment link is also safe: a Paystack reference that was already processed is not turned into a second order.
- **A payment is not lost if the browser is.** What is being bought is saved before the Paystack popup opens. A signed webhook (`/payments/webhook/`) and the browser redirect both settle from that record, under a row lock, so each payment is completed once and only for its own buyer and purpose.
- **The AI is not allowed to guess.** Order status and stock come straight from the database. The model only phrases answers. Shop rules come from one file (`products/shop_facts.py`) that also fills the questions page, and every price and link in an answer is checked against the live shop before the customer sees it.
- **Fraud scoring that fails safe.** Only high-confidence fraud is auto-hidden. Borderline reviews stay public and are flagged for staff, so a false positive never silently buries a real customer.
- **CI on every push.** GitHub Actions runs `manage.py check`, a missing-migrations check, the 156 Django tests and a TypeScript check of the storefront.

---

## 🤖 AI Shopping Assistant

The centerpiece feature: a chatbot built on Groq, designed to be genuinely trustworthy rather than just conversational.

- **It knows the whole shop.** The live product list goes with every question, with full details for the closest matches (budget, spelling mistakes and follow-ups like "the cheaper one" are understood)
- **One source for the rules.** Delivery, returns and payment answers come from `products/shop_facts.py`, the same list the questions page shows
- **Checked before it is shown.** `products/assistant.py` corrects a price that does not match the shop, removes links to products that do not exist and cleans loose formatting marks
- **Guardrails.** It never pretends to add to a cart or gives a discount. It sends people who want a lower price to the bargaining page
- **Product cards.** Each product it names comes with a picture, the price and a link
- **Its own memory for each chat.** Past chats are saved for customers and guests, and one chat never leaks into another
- **Order news from the database only**, and only for the customer's own orders
- **A second and third model** take over when the first is busy, and the shop search still answers when all of them are down

`products/tests_assistant.py` checks all of this without the model. `python manage.py assistant_eval` asks the live model 14 real customer situations and marks the answers.

---

## 🛡️ Review Fraud Detection

A tiered fraud-scoring system runs on every review and comment:

- Flags near-duplicate text copied across reviews, review bursts on a single product, brand-new accounts posting immediately, and generic text paired with extreme ratings
- High-confidence fraud is auto-hidden pending staff approval; borderline cases stay published but are flagged for manual review — genuine customer feedback is never silently buried on a false positive
- Full moderation queue built into the Django admin, with one-click approve/hide actions

---

## 🔑 Core Platform Features

- **Authentication** — email/password plus Google OAuth (via django-allauth)
- **Payments** — Paystack checkout (test mode) for card and bank transfer, verified server-side before an order is marked paid, plus an internal wallet
- **Order management** — full order lifecycle (pending → confirmed → shipped → delivered), tracking numbers, PDF invoices
- **Product catalog** — categories, flash sales with live countdown timers, price history tracking, stock/variant management
- **Wishlist, reviews & ratings, product recommendations** (AI-assisted, using the same Groq integration as the chatbot)
- **Support system** — ticketed customer support, FAQ system, contact form
- **Notifications** — in-app notification center with read/unread tracking
- **Wallet system** — internal wallet balance with top-up and spend tracking
- **Newsletter** — subscribe/unsubscribe with confirmation emails

---

## 📂 Project Structure

```
products/
    models.py             # Product, Order, Review, ChatConversation, and all core models
    views.py               # Request handling for the whole storefront
    utils.py                # Email sending, stock management
    assistant.py           # The shopping assistant: search, model, answer checks
    prompts.py             # How the assistant thinks, sells and writes
    shop_facts.py          # The shop's rules, used by the questions page and the assistant
    fraud_detection.py     # Review/comment fraud scoring engine
    admin.py                # Django admin customization, including moderation tools
templates/                # HTML templates (Bootstrap + Tailwind hybrid)
mywork/                    # Project settings and URL configuration
scripts/                   # Maintenance helpers
manage.py
```

---

## 🛠️ Running Locally

1. Clone the repository:
   ```bash
   git clone https://github.com/peterafolabi-dev/Retail-Logistics-Core.git
   cd Retail-Logistics-Core
   ```
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Set up environment variables (see `.env.example` if present, or check `settings.py` for required keys — Groq API key, Paystack keys, Google OAuth credentials, database URL).
4. Run migrations:
   ```bash
   python manage.py makemigrations
   python manage.py migrate
   ```
5. Start the server:
   ```bash
   python manage.py runserver
   ```

### Paystack webhook

In the Paystack dashboard, under Settings > API Keys & Webhooks, set the webhook URL to `https://redcart-ten.vercel.app/payments/webhook/`. Test and live mode each have their own.

### Running the tests
```bash
python manage.py test        # 156 Django tests
npx tsc --noEmit             # storefront typecheck
```

Older build notes and guides live in [`docs/notes/`](docs/notes/).

### Testing the assistant
```bash
python manage.py test products.tests_assistant   # no key needed
node scripts/test_ai_format.js                   # messy answers must come out clean
python manage.py assistant_eval                  # asks the live model, needs GROQ_API_KEY
```

---

## 🚀 Deployment

The Django store runs on Vercel with a Neon Postgres database (`render.yaml` is kept for a Render deployment). It uses:
- PostgreSQL for production data (SQLite for local development)
- Gunicorn as the WSGI server
- WhiteNoise for static file serving
- Tailwind CSS compiled at build time via `build.sh`

---

## 👤 Author

Afolabi Peter · [LinkedIn](https://www.linkedin.com/in/afolabipeter-dev)
Computer engineering student, FUT Minna — building RedCart solo while learning Django along the way.

---

## Next.js storefront (`app/`)

A fast, server-rendered storefront built with Next.js 15, React 19 and Tailwind. It reads the live catalog from Django's read-only API and hands off to Django for cart, checkout, Paystack payments and accounts, so there is one source of truth for orders and money.

| Endpoint | What it returns |
|---|---|
| `GET /products/api/v1/products/` | Paginated products. Query params: `q`, `category`, `sort` (`newest`, `price_asc`, `price_desc`, `name`), `on_sale=1`, `page`, `page_size` (max 48) |
| `GET /products/api/v1/products/<id>/` | One product with images, stock, published reviews and related items |

Pages: home (hero, categories, flash deals, new arrivals), `/shop` (search, category filter, sort, pagination, deals), `/shop/<id>` (gallery, sale price and countdown date, stock, reviews, related products).

### Run it locally

```bash
# terminal 1: Django on :8000
python manage.py runserver
# terminal 2: storefront on :3000
REDCART_API_URL=http://127.0.0.1:8000 npm run dev
```

### Deploy

1. Import the repo into Vercel (framework: Next.js, root directory: repo root).
2. Set `REDCART_API_URL` to the Django service URL, e.g. `https://redcart-ten.vercel.app`.
3. In the Vercel project for the Django store (not the Next.js storefront project), set STOREFRONT_ORIGINS to the storefront's Vercel URL so browsers may call the API directly.
