"""The assistant without the model: understanding, searching, and making answers safe to show."""
import json
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import resolve, reverse

from products import assistant, prompts
from products.models import Order, Product
from products.shop_facts import COMMON_QUESTIONS, facts_text


def product(name, price, category='Phones', stock=9, description='A good item.', **more):
    return Product.objects.create(name=name, price=price, category=category, stock=stock, image_url='http://x.test/a.png', description=description, **more)


class AssistantTests(TestCase):
    def setUp(self):
        cache.clear()
        assistant._resting.clear()
        self.a = product('Lumo A3', 98000, description='Big screen.\n\nHighlights\n• Two-day battery\n• 64 GB')
        self.b = product('Lumo A5', 142000, description='128 GB and a better camera')
        self.c = product('Zed Ultra', 1850000)
        self.gone = product('Lumo Old', 50000, stock=0)
        self.laptop = product('ThinkPad X1', 900000, 'Laptops', description='14-inch laptop for work')
        self.watch = product('Gold Watch', 45000, 'Watches')

    def names(self, message, history=()):
        cache.delete('assistant_catalog')
        return [p['name'] for p in assistant.search(message, history)[0]]

    def test_budget_is_understood(self):
        for text, want in {
            'phone under 200k': (None, 200000), 'phones below ₦150,000': (None, 150000), 'between 100k and 150k': (100000, 150000),
            'from 50 to 90k': (50000, 90000), 'above 1m': (1000000, None), 'my budget is 1.5 million': (None, 1500000),
            'iphone 15 pro': (None, None), 'a 65 inch tv': (None, None), 'two laptops': (None, None), 'gift 50k': (None, 50000),
        }.items():
            self.assertEqual(assistant.budget(text), want, text)

    def test_search_respects_budget_stock_and_meaning(self):
        self.assertEqual(self.names('phone under 120k'), ['Lumo A3'])
        self.assertNotIn('Lumo Old', self.names('lumo'))
        self.assertEqual(self.names('laptop'), ['ThinkPad X1'])
        self.assertEqual(self.names('cheapest phone')[0], 'Lumo A3')
        self.assertEqual(self.names('best phone')[0], 'Zed Ultra')
        self.assertEqual(self.names('do you have a drone'), [])
        found, how = assistant.search('laptop under 100k')
        self.assertEqual([p['name'] for p in found], ['ThinkPad X1'])
        self.assertIn('none of these fit', how)

    def test_spelling_mistakes_and_gifts(self):
        product('Sony Headphones', 380000, 'Electronics')
        self.assertEqual(self.names('wat is d best hedphone for travling')[0], 'Sony Headphones')
        self.assertIn('Gold Watch', self.names('gift for my girlfriend 50k'))
        self.assertEqual(assistant.budget('birthday present for my dad 200,000'), (None, 200000))

    def test_model_sees_the_whole_small_shop(self):
        with patch('products.assistant.ask_model', return_value='ok') as model:
            assistant.reply('what do you sell')
        system = model.call_args[0][0][0]['content']
        for name in ('Lumo A3', 'Zed Ultra', 'ThinkPad X1', 'Gold Watch'):
            self.assertIn(name, system)
        self.assertNotIn('Lumo Old', system)

    def test_follow_up_keeps_the_products_in_view(self):
        history = [{'role': 'user', 'content': 'phone for my mum under 200k'},
                   {'role': 'assistant', 'content': f'[Lumo A5](/products/product/{self.b.id}/), ₦142,000'}]
        self.assertEqual(self.names('what is the camera like on that', history)[0], 'Lumo A5')
        self.assertNotIn('Zed Ultra', self.names('anything cheaper', history))

    def test_answer_is_cleaned(self):
        items = assistant.catalog()
        raw = (f'* **[Lumo A3](/products/product/{self.a.id}/)** — ₦90,000\n• open **bold\n[Fake](/products/product/999999/), ₦5\n'
               f'Pick *one* now\u202ftoday')
        text = assistant.tidy(raw, items)
        self.assertEqual(text, f'- [Lumo A3](/products/product/{self.a.id}/), ₦98,000\n- open bold\nFake, ₦5\nPick one now today')
        self.assertEqual([c['name'] for c in assistant.cards(text, items)], ['Lumo A3'])
        self.assertEqual(assistant.tidy(f'The [Zed Ultra](/products/product/{self.c.id}/), ₦1, is fast', items), f'The [Zed Ultra](/products/product/{self.c.id}/), ₦1,850,000, is fast')

    def test_sale_price_is_used(self):
        from django.utils import timezone
        from datetime import timedelta
        sale = product('Sale Phone', 100000, sale_price=70000, sale_ends_at=timezone.now() + timedelta(days=1))
        cache.clear()
        text = assistant.tidy(f'[Sale Phone](/products/product/{sale.id}/) costs ₦100,000', assistant.catalog())
        self.assertIn('₦70,000', text)

    def test_every_link_in_the_guide_works(self):
        import re
        for path in re.findall(r'\((/products/[^)]+)\)', prompts.PRODUCT_RULES + prompts.OTHER_TOPICS + prompts.HUMAN):
            resolve(path)

    def test_the_rules_match_the_questions_page(self):
        page = self.client.get(reverse('products:faq')).content.decode()
        self.assertIn('14 days', page)
        for _, answer in COMMON_QUESTIONS:
            self.assertIn(answer, facts_text())

    def test_quick_answers_do_not_call_the_model(self):
        with patch('products.assistant.ask_model') as model:
            for text in ('hi', 'Good morning!', 'thanks', 'I want to talk to a human', 'where is my order?'):
                self.assertTrue(assistant.reply(text)['text'])
            model.assert_not_called()

    def test_buying_words_are_not_an_order_check(self):
        for text in ('I want to order 2 laptops', 'how do I order', 'can I cancel my order'):
            self.assertIsNone(assistant.ORDER.search(text), text)
        for text in ('order #12', 'track my order', "where's my order", 'my orders', 'order 1234'):
            self.assertIsNotNone(assistant.ORDER.search(text), text)

    def test_orders_are_private(self):
        one, two = User.objects.create_user('one'), User.objects.create_user('two')
        order = Order.objects.create(user=one, subtotal=98000)
        self.assertIn(str(order.id), assistant.order_answer(f'order #{order.id}', one))
        self.assertIn("can't find", assistant.order_answer(f'order #{order.id}', two))
        self.assertIn('sign in', assistant.order_answer('my orders', None))

    def test_model_gets_room_to_think_and_a_second_model(self):
        empty, good = Mock(), Mock()
        empty.json.return_value = {'choices': [{'message': {'content': ''}, 'finish_reason': 'length'}]}
        good.json.return_value = {'choices': [{'message': {'content': 'Hello.'}, 'finish_reason': 'stop'}]}
        with patch('products.utils._get_groq_api_key', return_value='k'), patch('products.assistant.requests.post', side_effect=[empty, good]) as post:
            self.assertEqual(assistant.ask_model([{'role': 'user', 'content': 'x'}]), 'Hello.')
        first, second = (c.kwargs['json'] for c in post.call_args_list)
        self.assertNotEqual(first['model'], second['model'])
        self.assertGreaterEqual(first['max_tokens'], 1000)

    def test_shop_still_helps_when_the_model_is_down(self):
        with patch('products.assistant.ask_model', return_value=None):
            answer = assistant.reply('phone under 120k')
        self.assertEqual([p['name'] for p in answer['products']], ['Lumo A3'])
        with patch('products.assistant.ask_model', return_value=None):
            self.assertIn('2 to 5 business days', assistant.reply('How long does shipping take?')['text'])
            self.assertIn('14 days', assistant.reply('can I get a refund')['text'])

    def test_budget_rules_the_backup_answer(self):
        product('Mum Blender', 300000, 'Home Appliances', description='Keeps turning all day. Get it for mum.')
        past = [{'role': 'assistant', 'content': f'Try the [Lumo A5](/products/product/{self.b.id}/), ₦142,000.'}]
        with patch('products.assistant.ask_model', return_value=None):
            shown = assistant.reply('My mum is turning 60, budget 50k, what can I get her?', past)['products']
        self.assertEqual([p['name'] for p in shown], ['Gold Watch'])

    def test_waits_a_moment_for_a_busy_model(self):
        busy, good = Mock(status_code=429, headers={'retry-after': '2'}), Mock(status_code=200)
        busy.raise_for_status.side_effect = assistant.requests.exceptions.HTTPError('429')
        good.json.return_value = {'choices': [{'message': {'content': 'Here.'}, 'finish_reason': 'stop'}]}
        n = len(assistant._models())
        with patch('products.utils._get_groq_api_key', return_value='k'), patch('products.assistant.time.sleep') as nap, \
                patch('products.assistant.requests.post', side_effect=[busy] * n + [good]):
            self.assertEqual(assistant.ask_model([]), 'Here.')
        nap.assert_called_once()

    def test_big_model_is_kept_for_hard_questions(self):
        self.assertEqual(assistant._pick('compare these two')[0], assistant.BIG)
        self.assertEqual(assistant._pick('do you sell blenders')[0], assistant.QUICK)
        assistant._resting[assistant.BIG] = assistant.time.monotonic() + 60
        self.assertNotIn(assistant.BIG, assistant._pick('compare these two'))

    def test_chat_remembers_only_its_own_conversation(self):
        seen = []

        def model(messages, **_):
            seen.append(messages)
            return 'Fine.'
        post = lambda **body: self.client.post(reverse('products:api-chat'), json.dumps(body), content_type='application/json').json()
        with patch('products.assistant.ask_model', side_effect=model):
            first = post(message='my name is Peter and I like the Lumo A3')
            post(message='what did I say', conversation_id=first['conversation_id'])
            post(message='a new chat about laptops')
        self.assertIn('Peter', str(seen[1][1:]))
        self.assertNotIn('Peter', str(seen[2]))

    def test_prompt_stays_inside_the_free_limit(self):
        for i in range(40):
            product(f'Lumo Number {i}', 100000 + i, description='word ' * 200)
        cache.clear()
        with patch('products.assistant.ask_model', return_value='ok') as model:
            assistant.reply('lumo phone')
        self.assertLess(len(model.call_args[0][0][0]['content']), 18000)
