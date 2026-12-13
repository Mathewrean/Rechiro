from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from users.models import FishermanProfile, User
from .models import Order, OrderItem, PaymentTransaction


class SellerAnalyticsTests(TestCase):
    def test_dashboard_counts_each_owned_linked_paid_line_once(self):
        seller = User.objects.create_user(username='seller', role='fisherman')
        other = User.objects.create_user(username='other', role='fisherman')
        buyer = User.objects.create_user(username='buyer', role='customer')
        FishermanProfile.objects.create(user=seller, phone='0700000000', location='Test')
        order = Order.objects.create(
            customer=buyer, order_number='synthetic-order', total_amount=100,
            customer_phone='0700000001', customer_email='buyer@example.test',
        )

        def line(owner, weight):
            return OrderItem.objects.create(
                order=order, fisherman=owner, fish_name='Tilapia', fish_type='tilapia',
                weight_kg=Decimal(weight), price_per_kg=Decimal('100'),
            )

        def payment(identifier, owner, item, payout='SUCCESS', status='COMPLETED'):
            PaymentTransaction.objects.create(
                order=order, order_item=item, fisherman=owner, buyer=buyer,
                transaction_id=identifier, amount=100, phone_number='0700000001',
                status=status, b2c_status=payout,
            )

        paid = line(seller, '2')
        payment('paid', seller, paid)
        payment('duplicate', seller, paid)
        awaiting = line(seller, '1.5')
        payment('awaiting', seller, awaiting, 'PENDING')
        payment('mismatched-owner', other, awaiting)
        payment('failed', seller, line(seller, '9'), status='FAILED')
        payment('legacy', seller, None)
        payment('other-seller', other, line(other, '15'))

        path = reverse('fishing:fisherman_dashboard')
        self.client.force_login(seller)
        response = self.client.get(path)
        self.assertContains(response, 'Buyer-paid items')
        self.assertContains(response, 'Settlement amounts are not verified here')
        self.assertEqual(response.context['paid_item_count'], 2)
        self.assertEqual(response.context['payout_success_count'], 1)
        self.assertEqual(response.context['payout_unconfirmed_count'], 1)
        self.assertEqual(response.context['total_items_sold'], Decimal('3.5'))

        FishermanProfile.objects.create(user=other, phone='0700000002', location='Test')
        self.client.force_login(other)
        response = self.client.get(path)
        self.assertEqual(response.context['paid_item_count'], 1)
        self.assertEqual(response.context['total_items_sold'], Decimal('15'))

        self.client.force_login(buyer)
        self.assertEqual(self.client.get(path).status_code, 302)

    def test_period_boundaries_and_weight_by_fish_type(self):
        now = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
        seller = User.objects.create_user(username='cohort-seller', role='fisherman')
        other = User.objects.create_user(username='cohort-other', role='fisherman')
        buyer = User.objects.create_user(username='cohort-buyer', role='customer')
        FishermanProfile.objects.create(user=seller, phone='0700000000', location='Test')

        def sale(key, owner, age, fish_type, weight):
            order = Order.objects.create(
                customer=buyer, order_number=key, total_amount=100,
                customer_phone='0700000001', customer_email='buyer@example.test',
            )
            Order.objects.filter(pk=order.pk).update(created_at=now - age)
            line = OrderItem.objects.create(
                order=order, fisherman=owner, fish_name=fish_type, fish_type=fish_type,
                weight_kg=Decimal(weight), price_per_kg=Decimal('100'),
            )
            PaymentTransaction.objects.create(
                order=order, order_item=line, fisherman=owner, buyer=buyer,
                transaction_id=key, amount=1, phone_number='0700000001',
                status='COMPLETED', b2c_status='SUCCESS',
            )

        sale('now', seller, timedelta(), 'tilapia', '3')
        sale('7exact', seller, timedelta(days=7), 'tilapia', '1')
        sale('7out', seller, timedelta(days=7, microseconds=1), 'catfish', '6')
        sale('30out', seller, timedelta(days=30, microseconds=1), 'catfish', '4')
        sale('90out', seller, timedelta(days=90, microseconds=1), 'catfish', '2')
        sale('future', seller, timedelta(microseconds=-1), 'catfish', '5')
        sale('other', other, timedelta(), 'catfish', '25')
        self.client.force_login(seller)
        path = reverse('fishing:fisherman_dashboard')

        with patch('fishing.views.timezone.now', return_value=now):
            seven = self.client.get(path, {'period': '7'})
            self.assertContains(seven, 'when the order was placed')
            self.assertEqual(seven.context['gross_paid_sales'], Decimal('400'))
            self.assertEqual(seven.context['paid_item_count'], 2)
            self.assertEqual(seven.context['payout_success_count'], 2)
            self.assertEqual(
                [(r['fish_type'], r['item_count'], r['weight'])
                 for r in seven.context['top_fish']],
                [('tilapia', 2, Decimal('4'))],
            )
            thirty = self.client.get(path, {'period': '30'})
            self.assertEqual(thirty.context['gross_paid_sales'], Decimal('1000'))
            self.assertEqual(
                [(r['fish_type'], r['item_count'], r['weight'])
                 for r in thirty.context['top_fish']],
                [('catfish', 1, Decimal('6')), ('tilapia', 2, Decimal('4'))],
            )
            ninety = self.client.get(path, {'period': '90'})
            self.assertEqual(ninety.context['paid_item_count'], 4)
            alltime = self.client.get(path, {'period': 'invalid'})
            self.assertEqual(alltime.context['analytics_period'], 'all')
            self.assertEqual(alltime.context['paid_item_count'], 5)
