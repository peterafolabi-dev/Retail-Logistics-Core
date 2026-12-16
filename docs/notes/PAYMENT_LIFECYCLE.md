# Paystack payment lifecycle operations

## Payment flow

Each checkout or wallet top-up creates a server-owned `PaymentAttempt` with a unique reference, customer, amount, NGN currency, and (for checkout) a cart and address snapshot. Attempts expire 24 hours after creation.

Paystack browser returns use `/payments/callback/`. The server looks up the attempt by reference and authenticated owner, then dispatches using the stored attempt kind. It does not accept a payment type from the browser. The handler verifies the transaction with Paystack before processing it.

Paystack `charge.success` webhooks use `/payments/webhook/`. The endpoint authenticates the raw request body with HMAC-SHA512 and `PAYSTACK_SECRET_KEY`, then independently verifies the reference with Paystack. Webhook payload amounts and status are not used to fulfill orders or credit wallets. Repeated deliveries are idempotent.

## Attempt states

- `pending`: intent was stored; Paystack initialization has not been confirmed.
- `initialized`: Paystack returned an authorization URL.
- `failed`: Paystack reported failure or abandonment. A later verified success before expiry may still complete the original intent.
- `expired`: the 24-hour payment window passed without a confirmed success. An expired successful payment is never fulfilled automatically.
- `paid`: a directly verified payment was processed into one order or one wallet credit.
- `reconciliation_required`: a successful transaction does not match the stored intent, or its status could not be checked. No fulfillment occurs until a later verification resolves it; unresolved cases remain auditable.
- `refund_required`: Paystack confirmed the intent after expiry, or a captured checkout cannot be fulfilled (for example, stock is exhausted). No automatic refund is issued; an operator must reconcile and refund through Paystack.

The admin shows attempts read-only. Operators should search by reference and resolve `reconciliation_required` and `refund_required` cases against Paystack before closing them.

## Scheduled reconciliation and deployment

The repository already uses Vercel Cron for the Django deployment. `vercel.json` schedules `/products/cron/reconcile-payments/` daily at 07:00 UTC. The endpoint checks a bounded batch of expired and unresolved attempts, verifies each with Paystack, and retries unresolved cases no more than about once per day. It uses the existing `CRON_SECRET` bearer authentication and does not need a customer session. The daily cadence is compatible with Vercel Hobby scheduling limits; the invocation may occur within the scheduled hour, so this is eventual reconciliation rather than a deadline guarantee. See [Vercel Cron usage limits](https://vercel.com/docs/schedules/cron-jobs/usage-and-pricing).

Set these secrets in the **Django deployment** environment:

- `PAYSTACK_SECRET_KEY`: Paystack secret key for the same test or live mode as the Paystack account configuration.
- `CRON_SECRET`: a long random value used by Vercel Cron and the reconciliation endpoint.

In the Paystack Dashboard, register the deployed Django URL ending in `/payments/webhook/` as the webhook URL. The shared `PAYSTACK_SECRET_KEY` is used to validate the signature. Ensure `SITE_URL` (or `PAYSTACK_CALLBACK_URL`) points browser returns to the Django `/payments/callback/` endpoint.

`render.yaml` describes an alternative Render web service and does not define a scheduled job. If deploying Django on Render instead of the Vercel deployment that owns `vercel.json`, configure an external scheduler to make an authenticated request to `/products/cron/reconcile-payments/` with `Authorization: Bearer <CRON_SECRET>`; choose a cadence supported by that scheduler. Do not assume the Vercel schedule invokes a separate Render service.

The reconciliation endpoint does not apply migrations. Deploy migration 0026 through the normal reviewed deployment process before enabling the new lifecycle code.
