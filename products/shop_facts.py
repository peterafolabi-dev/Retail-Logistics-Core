"""The shop's rules, in one place. The questions page shows them and the assistant answers from them,
so the two can never say different things. Change a rule here and both change."""

COMMON_QUESTIONS = [
    ('How does bargaining work?', 'Open a product and tap "Price it". Move the slider or type what you want to say. Madam Risi has a secret lowest price. When she agrees, that price is yours for 24 hours.'),
    ('How much is delivery?', 'It is free across Nigeria. It takes 2 to 5 business days. Lagos orders can arrive in 24 to 48 hours.'),
    ('How can I pay?', 'By card, bank transfer or USSD through Paystack, from your RedCart wallet, or in cash when the parcel arrives.'),
    ('When does the seller get my money?', 'After you say the order arrived. Until then it is held, and you can report a problem from your orders page.'),
    ('Can I return something?', 'Yes, within 14 days, if it is unused and still in its packaging. Your money comes back 5 to 7 business days after we receive it.'),
    ('Where is my order?', 'Sign in, open Orders and tap "Track order". You will see each step and the day it should arrive.'),
    ('Will RedCart ever ask for my PIN or OTP?', 'Never. Not by phone, SMS, WhatsApp or email. If someone does, it is not us.'),
]

# Only for the assistant. Each one is taken from the terms page or from how the site works.
MORE_FACTS = [
    'Delivery times are estimates. RedCart delivers inside Nigeria only.',
    'The customer pays to send a return back, unless the item is faulty, wrong or damaged.',
    'A damaged, wrong or missing order: contact support with the order number and photos.',
    'Electronics carry the maker\'s normal warranty. The time is different for each brand.',
    'One promo code per order. It is typed at checkout. Codes do not work on sale items unless the code says so.',
    'Some items can be insured against loss or damage at checkout for a small fee.',
    'A customer needs an account to place an order. Looking around and bargaining do not need one.',
    'Changing or cancelling an order that is already placed: contact support quickly with the order number.',
]


def facts_text():
    return '\n'.join([f'- {q} {a}' for q, a in COMMON_QUESTIONS] + [f'- {f}' for f in MORE_FACTS])
