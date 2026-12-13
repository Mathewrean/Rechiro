from decimal import Decimal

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
