"""Buying guides. Plain text, so they can be read and changed without touching a template."""

ARTICLES = [
    {
        'slug': 'how-to-bargain', 'title': 'How to get a good price from Madam Risi', 'minutes': 2,
        'colour': '#ffb3d1', 'dark': False, 'to': 'products:landing', 'label': 'Go and price something',
        'lead': 'She has a lowest price she will never tell you. Here is how to get near it.',
        'parts': [
            ('Start low, but not silly', 'If your first price is an insult she loses patience, and an angry seller does not come down. Start below what you want to pay and leave room to climb.'),
            ('Talk to her', 'You can type, not only move the slider. A kind word helps her mood. "It is too much" and "How much last?" both tell her you are serious.'),
            ('Do not be afraid to leave', 'Walking away is part of the game. When you say you are going, she may call you back with a better price.'),
            ('Buy two', 'If you need more than one, say so. She likes a customer who clears the table.'),
            ('When she agrees', 'The price is yours for 24 hours. It goes into your cart, and nobody can change it before then.'),
        ],
    },
    {
        'slug': 'spot-a-fake-shop', 'title': 'Five signs an online shop is fake', 'minutes': 3,
        'colour': '#2036b8', 'dark': True, 'to': 'products:stay-safe', 'label': 'How we keep you safe',
        'lead': 'Most online theft does not need hacking. It needs you to be in a hurry.',
        'parts': [
            ('They want you to pay a person', 'A real shop takes payment on its own checkout page. If someone sends a personal account number on WhatsApp, stop.'),
            ('The price makes no sense', 'A new phone at a third of the normal price is bait. Check two other shops first.'),
            ('The address is slightly wrong', 'Look at the top of your browser, letter by letter. One changed letter can be a different website.'),
            ('They ask for your PIN or OTP', 'No shop, bank or rider ever needs these. The code sent to your phone is your signature. Do not read it out to anyone.'),
            ('They rush you', '"Only ten minutes left, pay now." A real offer survives you asking a friend first.'),
        ],
    },
    {
        'slug': 'charger-watts', 'title': 'What the W on a charger means', 'minutes': 2,
        'colour': '#ffd9a0', 'dark': False, 'to': 'products:product-list', 'label': 'Look at chargers',
        'lead': 'Watts tell you how fast a charger can push power. More is not always better for you.',
        'parts': [
            ('Your phone decides', 'A phone only takes what it was made to take. A 65W charger will not burn a 20W phone. The phone simply asks for less.'),
            ('Match the big thing', 'Look at the largest device you own. Many phones are happy with 20W to 30W. Many laptops that charge by USB-C need 45W or 65W.'),
            ('The cable matters too', 'A thin old cable can hold back a strong charger. For a laptop, check that the cable says 60W or 100W.'),
            ('Heat is the warning', 'Warm is normal. Too hot to hold is not. Unplug it and stop using it.'),
        ],
    },
    {
        'slug': 'shoe-size-at-home', 'title': 'Find your shoe size at home', 'minutes': 2,
        'colour': '#e0281b', 'dark': True, 'to': 'products:product-list', 'label': 'Look at shoes',
        'lead': 'You need a sheet of paper, a pen and a ruler. It takes less time than returning a pair.',
        'parts': [
            ('Do it in the evening', 'Feet swell a little during the day. If the shoe fits at 7pm it will fit in the morning.'),
            ('Trace and measure', 'Stand on the paper with your full weight. Mark the back of your heel and the tip of your longest toe. Measure between the marks in centimetres.'),
            ('Do both feet', 'One foot is usually longer. Use the bigger number.'),
            ('Add a little room', 'Add about one centimetre, then compare it with the size chart for that brand. Sizes differ between brands, so do not trust the number from your old pair.'),
        ],
    },
]


def by_slug(slug):
    return next((a for a in ARTICLES if a['slug'] == slug), None)
