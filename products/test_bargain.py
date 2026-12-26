import json
import random
import time

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from . import bargain
from .models import Product


class MadamRisiTests(SimpleTestCase):
    def test_no_buyer_ever_gets_below_her_lowest_price_or_sees_a_price_go_up(self):
        for seed in range(1500):
            r = random.Random(seed)
            price = r.choice([900, 1500, 25000, 45000, 185000, 850000, 3200000])
            s = bargain.start(price, seed)
            for _ in range(18):
                text = r.choice(['last price', 'abeg', 'i am going', 'ok', str(int(price * r.uniform(.2, 1.2))), '3 pieces', '1 piece', 'too much', 'student', '', '-5', '0', '99999999999999999999',
                                 f'{price * .9 / 1000}k', 'stupid', '2 pieces for ' + str(price)])
                ask, pieces = s['ask'], s['pieces']
                out = bargain.answer(s, text)
                self.assertGreaterEqual(s['ask'], bargain.lowest(s), text)
                if s['pieces'] >= pieces:
                    self.assertLessEqual(s['ask'], ask, text)
                self.assertTrue(out['say'])
                if s['deal']:
                    self.assertGreaterEqual(s['deal'], price * (1 - bargain.MOST_OFF - .061) - 1)
                    self.assertLessEqual(s['deal'], price)
                    break

    def test_she_understands_how_people_write_prices(self):
        for text, want in {'150k': 150000, '₦150,000': 150000, 'take 150': 150000, '1.2m': 1200000, 'i have 90 thousand': 90000, '150000 last': 150000}.items():
            self.assertEqual(bargain.read(text, 185000)[:2], ('offer', want), text)
        self.assertEqual(bargain.read('700', 900)[1], 700)
        self.assertEqual(bargain.read('2 pieces for 300k', 185000), ('offer', 300000, 2))
        self.assertEqual(bargain.read('i will buy two', 185000), ('pieces', None, 2))
        for text, want in {'How much last?': 'last', 'I am going to another shop': 'walk', 'abeg my fine madam': 'sweet', 'I am a student': 'poor', 'e too much': 'high', 'ok': 'yes', 'okay deal': 'huh', 'blue': 'huh', 'you are a thief': 'rude'}.items():
            self.assertEqual(bargain.read(text, 185000)[0], want, text)

    def test_the_walk_away_trick_works_once(self):
        s = bargain.start(185000, 3)
        bargain.answer(s, 'I am going')
        once = s['ask']
        self.assertLess(once, 185000)
        bargain.answer(s, 'I am going')
        self.assertEqual(s['ask'], once)

    def test_an_honest_seller_does_not_take_more_than_she_asked(self):
        s = bargain.start(185000, 3)
        self.assertEqual(bargain.answer(s, '500000')['kind'], 'deal')
        self.assertEqual(s['deal'], 185000)

    def test_the_lowest_price_is_secret_until_the_deal(self):
        s = bargain.start(185000, 3)
        self.assertNotIn(str(s['floor']), json.dumps(bargain.public(s)))
        bargain.answer(s, 'ok')
        self.assertEqual(bargain.public(s)['lowest'], bargain.lowest(s))


class PricePageTests(TestCase):
    def setUp(self):
        self.p = Product.objects.create(name='Jordan 1', price=185000, stock=8, category='Sneakers', image_url='https://example.com/a.jpg')
        self.user = User.objects.create_user('ada', 'ada@example.com', 'pass-12345')

    def talk(self, text):
        return self.client.post(reverse('products:price-say', args=[self.p.id]), json.dumps({'text': text}), content_type='application/json').json()

    def secret(self):
        return self.client.session['bargains'][str(self.p.id)]

    def test_a_guest_can_bargain_and_the_page_never_shows_the_secret(self):
        page = self.client.get(reverse('products:price', args=[self.p.id]))
        self.assertContains(page, 'Bargain for Jordan 1')
        floor = self.secret()['floor']
        for body in (page.content.decode(), json.dumps(self.talk('150k'))):
            self.assertNotIn(str(floor), body)
            self.assertNotIn(f'{floor:,}', body)

    def test_the_front_page_opens_with_a_bargain(self):
        self.assertContains(self.client.get(reverse('products:landing')), 'data-stall')

    def test_the_agreed_price_reaches_the_cart_and_the_total(self):
        self.client.force_login(self.user)
        self.client.get(reverse('products:price', args=[self.p.id]))
        self.talk('I am going')
        deal = self.talk('ok')['state']['deal']
        self.assertLess(deal, 185000)
        page = self.client.get(reverse('products:price-take', args=[self.p.id]), follow=True)
        self.assertContains(page, 'Agreed price')
        self.assertEqual(page.context['total'], deal)

    def test_nothing_goes_in_the_cart_without_a_deal(self):
        self.client.force_login(self.user)
        self.client.get(reverse('products:price', args=[self.p.id]))
        self.client.get(reverse('products:price-take', args=[self.p.id]) + '?price=1')
        self.assertEqual(self.client.session.get('cart', {}), {})

    def test_a_deal_survives_signing_in(self):
        self.client.get(reverse('products:price', args=[self.p.id]))
        deal = self.talk('ok')['state']['deal']
        self.assertEqual(self.client.get(reverse('products:price-take', args=[self.p.id])).status_code, 302)
        self.client.login(username='ada', password='pass-12345')
        self.client.get(reverse('products:price-take', args=[self.p.id]))
        self.assertEqual(self.client.session['cart'][str(self.p.id)]['price'], deal)

    def cart(self, **kw):
        self.client.force_login(self.user)
        session = self.client.session
        session['cart'] = {str(self.p.id): {'quantity': 3, 'price': 150000.0, 'pieces': 3, 'until': time.time() + 600, **kw}}
        session.save()
        return self.client.get(reverse('products:view-cart')).context['total']

    def test_when_the_agreed_price_stops_holding(self):
        self.assertEqual(self.cart(), 450000)
        self.assertEqual(self.cart(until=time.time() - 1), 555000)
        self.assertEqual(self.cart(quantity=1), 185000, 'a price for three is not a price for one')
        self.assertEqual(self.cart(quantity=6), 185000 * 6, 'no more than five pieces')

    def test_a_cheaper_sale_wins_over_an_older_deal(self):
        Product.objects.filter(pk=self.p.pk).update(price=140000)
        self.assertEqual(self.cart(), 420000)

    def test_only_one_deal_a_day(self):
        self.client.get(reverse('products:price', args=[self.p.id]))
        deal = self.talk('ok')['state']['deal']
        self.client.get(reverse('products:price', args=[self.p.id]))
        self.assertEqual(self.talk('100k')['state']['deal'], deal)

    def test_out_of_stock_cannot_be_priced(self):
        Product.objects.filter(pk=self.p.pk).update(stock=0)
        self.assertRedirects(self.client.get(reverse('products:price', args=[self.p.id])), reverse('products:product-detail', args=[self.p.id]))
