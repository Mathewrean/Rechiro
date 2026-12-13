from datetime import timedelta
from io import BytesIO
from PIL import Image as PILImage
from django.core.files.base import ContentFile
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.paginator import Paginator
from django.http import JsonResponse
from django.db import transaction, models
from django.db.models import Sum, Count, Avg
from django.views.decorators.http import require_http_methods
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone
from django.conf import settings
from decimal import Decimal
import json
import logging
from urllib.parse import urlparse
from collections import defaultdict

from .models import (
    Fish, Cart, CartItem, Order, OrderItem, PaymentTransaction, Delivery, FishTransactionLog,
    PickupPoint, DeliveryAuditLog, SellerNotification, PlatformFeeLog, ChairmanApprovalRequest,
    UserNotification, ContactMessage, FAQCategory, FAQ, HelpArticle, FishReview
)
from .mpesa_service import MpesaService, initiate_stk_push, process_payment_callback
from .forms import ContactForm, ReviewForm
from users.models import FishermanProfile, CustomerProfile, User, BeachChairmanProfile

logger = logging.getLogger(__name__)

MAX_IMAGE_SIZE = (1200, 1200)
IMAGE_QUALITY = 85


def _process_image(uploaded_image):
    try:
        file_bytes = uploaded_image.read()
        img = PILImage.open(BytesIO(file_bytes))
        if img.mode in ('RGBA', 'P'):
            img = img.convert('RGB')
        img.thumbnail(MAX_IMAGE_SIZE, PILImage.LANCZOS)
        buffer = BytesIO()
        img.save(buffer, format='JPEG', quality=IMAGE_QUALITY)
        buffer.seek(0)
        return ContentFile(buffer.read(), name=uploaded_image.name.rsplit('.', 1)[0] + '.jpg')
    except Exception:
        uploaded_image.seek(0)
        return uploaded_image


def _is_delivery_user(user):
    return user.is_authenticated and (user.role == 'delivery' or user.role == 'admin' or user.is_staff)


def _order_payment_confirmed(order):
    return order.transactions.filter(status='COMPLETED').exists()


def _fisherman_payment_ready(profile, fisherman_user):
    """
    Determine if fisherman can receive checkout-triggered STK requests.
    Uses fallback phone from profile/user when mpesa_phone is not explicitly set.
    """
    payment_phone = profile.mpesa_phone or profile.phone or fisherman_user.phone
    if not payment_phone:
        return False, "missing M-Pesa phone number"

    payment_type = profile.mpesa_payment_type or 'STK_PUSH'
    if payment_type == 'PAYBILL' and not profile.mpesa_paybill_number:
        return False, "missing Paybill number"
    if payment_type == 'TILL' and not profile.mpesa_till_number:
        return False, "missing Till number"
    return True, ""


def _is_public_callback_url(url_value):
    if not url_value:
        return False
    parsed = urlparse(url_value)
    if parsed.scheme not in ['http', 'https'] or not parsed.netloc:
        return False
    host = parsed.hostname or ''
    if host in ['localhost', '127.0.0.1', '0.0.0.0']:
        return False
    return True

def fish_marketplace(request):
    """Display all available fish in Amazon-style grid layout"""
    fish_list = Fish.objects.none()
    try:
        fish_list = Fish.objects.filter(
            status='available',
            available_weight__gt=0
        ).select_related('fisherman').order_by('-created_at')
    except Exception:
        fish_list = Fish.objects.none()
    
    # Filters
    fish_type_filter = request.GET.get('fish_type')
    min_price = request.GET.get('min_price')
    max_price = request.GET.get('max_price')
    sort_by = request.GET.get('sort', '-created_at')
    
    if fish_type_filter:
        try:
            fish_list = fish_list.filter(fish_type__icontains=fish_type_filter)
        except Exception:
            pass
    
    if min_price:
        try:
            fish_list = fish_list.filter(price_per_kg__gte=min_price)
        except Exception:
            pass
    
    if max_price:
        try:
            fish_list = fish_list.filter(price_per_kg__lte=max_price)
        except Exception:
            pass
    
    # Sort
    try:
        if sort_by == 'price_low':
            fish_list = fish_list.order_by('price_per_kg')
        elif sort_by == 'price_high':
            fish_list = fish_list.order_by('-price_per_kg')
        elif sort_by == 'weight':
            fish_list = fish_list.order_by('-available_weight')
        else:
            fish_list = fish_list.order_by('-created_at')
    except Exception:
        pass
    
    # Pagination
    try:
        paginator = Paginator(fish_list, 12)
        page_number = request.GET.get('page')
        page_obj = paginator.get_page(page_number)
    except Exception:
        page_obj = []
    
    # Get cart count for navbar
    cart_count = 0
    user = getattr(request, 'user', None)
    if user and user.is_authenticated:
        try:
            cart = Cart.objects.get(user=user)
            cart_count = cart.get_total_items()
        except (Cart.DoesNotExist, Exception):
            pass
    
    # Get fish type choices safely
    fish_types = []
    try:
        fish_types = list(Fish.FISH_TYPE_CHOICES)
    except Exception:
        fish_types = []
    
    context = {
        'page_obj': page_obj,
        'cart_count': cart_count,
        'fish_type_filter': fish_type_filter,
        'min_price': min_price,
        'max_price': max_price,
        'sort_by': sort_by,
        'fish_types': fish_types,
    }
    return render(request, 'fishing/marketplace.html', context)


def fish_detail(request, fish_id):
    """Display detailed fish information with weight selection"""
    fish = get_object_or_404(Fish, id=fish_id)

    # Get related fish from same fisherman
    related_fish = Fish.objects.filter(
        fisherman=fish.fisherman,
        status='available',
        available_weight__gt=0
    ).exclude(id=fish.id)[:4]

    # Get fisherman profile
    fisherman_profile = None
    try:
        fisherman_profile = fish.fisherman.fisherman_profile
    except FishermanProfile.DoesNotExist:
        pass

    # Reviews + rating analytics
    reviews = fish.reviews.filter(is_approved=True).select_related('user')[:50]
    rating_distribution = list(
        fish.reviews.filter(is_approved=True)
        .values('rating').annotate(count=Count('id')).order_by('-rating')
    )
    dist_map = {r['rating']: r['count'] for r in rating_distribution}
    total_reviews = fish.review_count
    pct_total = total_reviews or 1
    rating_breakdown = [
        (star, dist_map.get(star, 0), round(dist_map.get(star, 0) / pct_total * 100, 1))
        for star in range(5, 0, -1)
    ]
    user_review = None
    if request.user.is_authenticated:
        user_review = fish.reviews.filter(user=request.user).first()
    review_form = ReviewForm(instance=user_review)

    # Cart item in current cart
    in_cart = False
    cart_weight = 0
    if request.user.is_authenticated:
        try:
            cart = Cart.objects.get(user=request.user)
            cart_item = CartItem.objects.filter(cart=cart, fish=fish).first()
            if cart_item:
                in_cart = True
                cart_weight = cart_item.weight_kg
        except Cart.DoesNotExist:
            pass

    share_url = request.build_absolute_uri(fish.get_absolute_url())
    og = fish.get_og_metadata()

    context = {
        'fish': fish,
        'related_fish': related_fish,
        'fisherman_profile': fisherman_profile,
        'in_cart': in_cart,
        'cart_weight': cart_weight,
        'reviews': reviews,
        'rating_breakdown': rating_breakdown,
        'user_review': user_review,
        'review_form': review_form,
        'share_url': share_url,
        'og': og,
    }
    return render(request, 'fishing/fish_detail.html', context)


@login_required
def add_review(request, fish_id):
    """Submit or update a customer review for a fish listing"""
    fish = get_object_or_404(Fish, id=fish_id)

    if request.user.role != 'customer':
        messages.error(request, 'Only customers can leave reviews.')
        return redirect('fishing:fish_detail', fish_id=fish.id)

    if request.method == 'POST':
        existing = fish.reviews.filter(user=request.user).first()
        form = ReviewForm(request.POST, instance=existing)
        if form.is_valid():
            review = form.save(commit=False)
            review.fish = fish
            review.user = request.user
            review.save()
            if existing:
                messages.success(request, 'Your review has been updated.')
            else:
                messages.success(request, 'Thanks! Your review was posted.')
            return redirect('fishing:fish_detail', fish_id=fish.id)
        messages.error(request, 'Please correct the errors below.')

    return redirect('fishing:fish_detail', fish_id=fish.id)


@login_required
def add_to_cart(request, fish_id):
    """Add fish to shopping cart"""
    fish = get_object_or_404(Fish, id=fish_id)
    
    if fish.status != 'available':
        messages.error(request, 'This fish is not available for purchase.')
        return redirect('fishing:fish_detail', fish_id=fish.id)
    
    if request.method == 'POST':
        try:
            weight = Decimal(str(request.POST.get('weight', '1')))
        except (ValueError, TypeError):
            weight = Decimal('1')
        
        # Validate weight
        if weight <= Decimal('0'):
            weight = Decimal('1')
        if weight > fish.available_weight:
            weight = fish.available_weight
            messages.warning(request, f'Maximum available weight is {fish.available_weight}kg')
        
        # Get or create cart
        cart, created = Cart.objects.get_or_create(user=request.user)
        
        # Check if item already in cart
        cart_item, item_created = CartItem.objects.get_or_create(
            cart=cart,
            fish=fish,
            defaults={'weight_kg': weight}
        )
        
        if not item_created:
            # Update existing item weight
            cart_item.weight_kg = weight
            cart_item.save()
            messages.success(request, f'Updated {fish.name} to {weight}kg in cart.')
        else:
            messages.success(request, f'Added {fish.name} ({weight}kg) to cart.')
        
        return redirect('fishing:cart')
    
    return redirect('fishing:fish_detail', fish_id=fish.id)


@login_required
def cart_view(request):
    """Display shopping cart"""
    try:
        cart = Cart.objects.get(user=request.user)
        items = cart.items.select_related('fish', 'fish__fisherman').all()
    except Cart.DoesNotExist:
        cart = None
        items = []
    
    # Calculate totals
    total_weight = sum(item.get_total_weight() for item in items)
    total_price = sum(item.get_total_price() for item in items)
    
    # Check availability before checkout
    unavailable_items = []
    for item in items:
        if not item.fish.is_available() or item.weight_kg > item.fish.available_weight:
            unavailable_items.append(item)
    
    context = {
        'cart': cart,
        'items': items,
        'total_weight': total_weight,
        'total_price': total_price,
        'unavailable_items': unavailable_items,
    }
    return render(request, 'fishing/cart.html', context)


@login_required
def update_cart_item(request, item_id):
    """Update cart item weight"""
    cart_item = get_object_or_404(CartItem, id=item_id, cart__user=request.user)
    
    if request.method == 'POST':
        try:
            weight = Decimal(str(request.POST.get('weight', '1')))
        except (ValueError, TypeError):
            weight = Decimal('1')
        
        # Validate weight
        if weight <= Decimal('0'):
            messages.error(request, 'Weight must be greater than 0.')
            return redirect('fishing:cart')
        
        if weight > cart_item.fish.available_weight:
            weight = cart_item.fish.available_weight
            messages.warning(request, f'Maximum available is {cart_item.fish.available_weight}kg')
        
        cart_item.weight_kg = weight
        cart_item.save()
        messages.success(request, f'Updated {cart_item.fish.name} to {weight}kg.')
    
    return redirect('fishing:cart')


@login_required
def remove_from_cart(request, item_id):
    """Remove item from cart"""
    cart_item = get_object_or_404(CartItem, id=item_id, cart__user=request.user)
    fish_name = cart_item.fish.name
    cart_item.delete()
    messages.success(request, f'Removed {fish_name} from cart.')
    return redirect('fishing:cart')


@login_required
def checkout_initiate(request):
    """Initiate checkout process"""
    try:
        cart = Cart.objects.get(user=request.user)
        items = cart.items.select_related('fish', 'fish__fisherman').all()
    except Cart.DoesNotExist:
        messages.error(request, 'Your cart is empty.')
        return redirect('fishing:marketplace')
    
    if not items:
        messages.error(request, 'Your cart is empty.')
        return redirect('fishing:marketplace')
    if not request.user.phone:
        messages.error(request, 'Please add a phone number to your profile.')
        return redirect('users:edit_profile')
    
    # Validate all items are still available
    for item in items:
        if not item.fish.is_available():
            messages.error(request, f'{item.fish.name} is no longer available.')
            return redirect('fishing:cart')
        if item.weight_kg > item.fish.available_weight:
            messages.error(request, f'Not enough {item.fish.name} in stock.')
            return redirect('fishing:cart')
    
    # Calculate totals
    total_weight = sum(item.get_total_weight() for item in items)
    total_price = sum(item.get_total_price() for item in items)
    
    # Get customer profile for delivery info
    customer_profile = None
    if request.user.role == 'customer':
        try:
            customer_profile = request.user.customer_profile
        except CustomerProfile.DoesNotExist:
            messages.warning(request, 'Please complete your profile before checkout.')
            return redirect('users:edit_profile')
    
    context = {
        'cart': cart,
        'items': items,
        'total_weight': total_weight,
        'total_price': total_price,
        'customer_profile': customer_profile,
        'pickup_points': PickupPoint.objects.all().order_by('name'),
    }
    return render(request, 'fishing/checkout.html', context)


@login_required
def checkout_process(request):
    """Process checkout and initiate M-Pesa STK push per fisherman-linked fish item."""
    if request.method != 'POST':
        return redirect('fishing:cart')
    
    try:
        cart = Cart.objects.get(user=request.user)
        items = cart.items.select_related('fish', 'fish__fisherman').all()
    except Cart.DoesNotExist:
        messages.error(request, 'Your cart is empty.')
        return redirect('fishing:marketplace')
    if not items:
        messages.error(request, 'Your cart is empty.')
        return redirect('fishing:marketplace')
    if request.user.role == 'customer':
        if not request.user.email:
            messages.error(request, 'Add an email address in your profile first.')
            return redirect('users:edit_profile')
    if not _is_public_callback_url(getattr(settings, 'MPESA_CALLBACK_URL', '')):
        messages.error(
            request,
            'Payment callback URL is not publicly accessible. Set MPESA_CALLBACK_URL to your live ngrok/public URL.'
        )
        return redirect('fishing:checkout_initiate')
    
    # Get form data
    fulfillment_method = request.POST.get('fulfillment_method', 'delivery')
    delivery_location = request.POST.get('delivery_location', '')
    delivery_address = request.POST.get('delivery_address', '')
    delivery_notes = request.POST.get('delivery_notes', '')
    pickup_point_id = request.POST.get('pickup_point')
    
    # Validate customer profile for delivery
    if fulfillment_method == 'delivery':
        if not delivery_location:
            messages.error(request, 'Please provide a delivery location.')
            return redirect('fishing:checkout_initiate')
    if fulfillment_method == 'pickup' and not pickup_point_id:
        messages.error(request, 'Please select a pickup point.')
        return redirect('fishing:checkout_initiate')
    
    # Validate items and settlement destination.
    fishermen_profiles = {}
    for item in items:
        if item.weight_kg <= Decimal('0'):
            messages.error(request, f'Invalid weight for {item.fish.name}.')
            return redirect('fishing:cart')
        if item.fish.price_per_kg <= Decimal('0'):
            messages.error(request, f'Invalid price-per-kg for {item.fish.name}.')
            return redirect('fishing:cart')
        if item.weight_kg > item.fish.available_weight or not item.fish.is_available():
            messages.error(request, f'{item.fish.name} is no longer available in requested weight.')
            return redirect('fishing:cart')
        try:
            profile = item.fish.fisherman.fisherman_profile
        except FishermanProfile.DoesNotExist:
            messages.error(request, f'Fisherman profile missing for {item.fish.name}.')
            return redirect('fishing:cart')
        is_ready, reason = _fisherman_payment_ready(profile, item.fish.fisherman)
        if not is_ready:
            messages.error(
                request,
                f'Fisherman for {item.fish.name} is not payment-ready ({reason}).'
            )
            return redirect('fishing:cart')
        if not profile.is_verified:
            # Auto-verify when complete M-Pesa config is present.
            profile.is_verified = True
            profile.save(update_fields=['is_verified', 'updated_at'])
        if not profile.mpesa_phone:
            profile.mpesa_phone = profile.phone or item.fish.fisherman.phone
            profile.save(update_fields=['mpesa_phone', 'updated_at'])
        fishermen_profiles[item.fish.fisherman_id] = profile

    pickup_point = None
    if pickup_point_id:
        pickup_point = get_object_or_404(PickupPoint, id=pickup_point_id)
    
    # Create order
    with transaction.atomic():
        order = Order.objects.create(
            customer=request.user,
            total_amount=Decimal('0.00'),
            fulfillment_method=fulfillment_method,
            pickup_point=pickup_point,
            delivery_location=delivery_location,
            delivery_address=delivery_address,
            delivery_notes=delivery_notes,
            customer_phone=request.user.phone,
            customer_email=request.user.email,
            status='PENDING'
        )
        
        # Create order items
        for item in items:
            OrderItem.objects.create(
                order=order,
                fish=item.fish,
                fisherman=item.fish.fisherman,
                fish_name=item.fish.name,
                fish_type=item.fish.fish_type,
                weight_kg=item.weight_kg,
                price_per_kg=item.fish.price_per_kg,
                total_price=item.get_total_price()
            )
            
            # Log transaction
            FishTransactionLog.objects.create(
                fish=item.fish,
                action='RESERVED',
                user=request.user,
                weight_change=item.weight_kg,
                notes=f'Reserved for Order #{order.order_number}'
            )

        order.calculate_financials()
        order.save(update_fields=['total_amount', 'platform_fee', 'fishermen_net_amount'])

        # Create payment requests item-by-item to settle directly to each fisherman.
        payment_errors = []
        for order_item in order.items.select_related('fisherman', 'fish'):
            fisher_profile = fishermen_profiles.get(order_item.fisherman_id)
            payment_result = initiate_stk_push(
                phone_number=request.user.phone,
                amount=float(order_item.total_price),
                order_number=order.order_number,
                business_shortcode=None,
                account_reference=f"{order.order_number}-{order_item.id}",
                transaction_type='CustomerPayBillOnline',
            )
            if payment_result.get('success'):
                PaymentTransaction.objects.create(
                    order=order,
                    order_item=order_item,
                    buyer=request.user,
                    fisherman=order_item.fisherman,
                    transaction_id=payment_result.get('merchant_request_id') or f"{order.order_number}-{order_item.id}",
                    merchant_request_id=payment_result.get('merchant_request_id', ''),
                    checkout_request_id=payment_result.get('checkout_request_id', ''),
                    amount=order_item.total_price,
                    unit_price_per_kg=order_item.price_per_kg,
                    weight_kg=order_item.weight_kg,
                    platform_fee=order_item.platform_fee,
                    net_payout=order_item.fisherman_net_payout,
                    phone_number=request.user.phone,
                    status='PENDING',
                )
            else:
                payment_errors.append(f"{order_item.fish_name}: {payment_result.get('error', 'Unknown error')}")
                PaymentTransaction.objects.create(
                    order=order,
                    order_item=order_item,
                    buyer=request.user,
                    fisherman=order_item.fisherman,
                    transaction_id=f"FAILED-{order.order_number}-{order_item.id}",
                    amount=order_item.total_price,
                    unit_price_per_kg=order_item.price_per_kg,
                    weight_kg=order_item.weight_kg,
                    platform_fee=order_item.platform_fee,
                    net_payout=order_item.fisherman_net_payout,
                    phone_number=request.user.phone,
                    status='FAILED',
                    result_desc=payment_result.get('error', 'STK push failed'),
                )

        # Clear cart after creating order + transactions.
        cart.clear()

        if payment_errors:
            order.status = 'FAILED'
            order.save(update_fields=['status', 'updated_at'])
            messages.error(request, f'One or more STK requests failed: {"; ".join(payment_errors)}')
        else:
            messages.success(request, 'STK push sent for each listing. Complete payment prompts on your phone.')
        return redirect('fishing:order_detail', order_number=order.order_number)


@csrf_exempt
def mpesa_callback(request):
    """Handle M-Pesa payment callback"""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Invalid method'}, status=400)
    
    try:
        raw_data = request.body.decode('utf-8')
        logger.info('M-Pesa callback payload: %s', raw_data)
        result = process_payment_callback(raw_data)
        checkout_request_id = result.get('checkout_request_id')
        if not checkout_request_id:
            logger.error('M-Pesa callback missing checkout_request_id. Parsed result=%s', result)
            return JsonResponse({'status': 'error', 'message': 'Missing checkout request id'}, status=400)

        with transaction.atomic():
            try:
                payment_txn = PaymentTransaction.objects.select_for_update().select_related('order', 'order_item').get(
                    checkout_request_id=checkout_request_id
                )
            except PaymentTransaction.DoesNotExist:
                logger.error('Transaction not found for checkout_request_id=%s', checkout_request_id)
                return JsonResponse({'status': 'error', 'message': 'Transaction not found'}, status=404)

            order = payment_txn.order

            # Idempotency: callback already handled.
            if payment_txn.status == 'COMPLETED':
                logger.info('Duplicate callback ignored for checkout_request_id=%s', checkout_request_id)
                return JsonResponse({'status': 'success', 'message': 'Already processed'})

            result_code = result.get('result_code')
            try:
                normalized_result_code = int(result_code)
            except (TypeError, ValueError):
                normalized_result_code = -1

            if normalized_result_code == 0 and result.get('success'):
                callback_amount = result.get('amount')
                if callback_amount is not None:
                    try:
                        callback_amount_dec = Decimal(str(callback_amount)).quantize(Decimal('0.01'))
                    except Exception:
                        logger.error('Invalid callback amount for checkout_request_id=%s amount=%s', checkout_request_id, callback_amount)
                        return JsonResponse({'status': 'error', 'message': 'Invalid callback amount'}, status=400)
                    if callback_amount_dec != payment_txn.amount:
                        payment_txn.status = 'FAILED'
                        payment_txn.result_desc = 'Amount mismatch in callback validation'
                        payment_txn.result_code = normalized_result_code
                        payment_txn.save(update_fields=['status', 'result_desc', 'result_code', 'updated_at'])
                        logger.error(
                            'Amount mismatch for checkout_request_id=%s expected=%s got=%s',
                            checkout_request_id, payment_txn.amount, callback_amount_dec
                        )
                        return JsonResponse({'status': 'error', 'message': 'Callback amount validation failed'}, status=400)

                receipt_number = result.get('transaction_id', '') or ''
                platform_fee = (payment_txn.amount * Decimal('0.02')).quantize(Decimal('0.01'))
                net_payout = (payment_txn.amount - platform_fee).quantize(Decimal('0.01'))
                if payment_txn.platform_fee != platform_fee or payment_txn.net_payout != net_payout:
                    payment_txn.platform_fee = platform_fee
                    payment_txn.net_payout = net_payout
                payment_txn.mpesa_receipt_number = receipt_number
                payment_txn.result_code = normalized_result_code
                payment_txn.result_desc = result.get('result_desc', '')
                payment_txn.status = 'COMPLETED'
                payment_txn.save(update_fields=[
                    'mpesa_receipt_number', 'result_code', 'result_desc', 'status',
                    'platform_fee', 'net_payout', 'updated_at'
                ])

                if payment_txn.order_item and payment_txn.order_item.fulfillment_status != 'PAID':
                    payment_txn.order_item.fulfillment_status = 'PAID'
                    payment_txn.order_item.save(update_fields=['fulfillment_status'])
                    FishTransactionLog.objects.create(
                        fish=payment_txn.order_item.fish,
                        action='PAYMENT_RECEIVED',
                        user=order.customer,
                        weight_change=payment_txn.order_item.weight_kg,
                        notes=(
                            f'Buyer={order.customer_id}, Fisherman={payment_txn.fisherman_id}, '
                            f'Fish={payment_txn.order_item.fish_name}, WeightKg={payment_txn.weight_kg}, '
                            f'UnitPrice={payment_txn.unit_price_per_kg}, Total={payment_txn.amount}, '
                            f'PlatformFee={payment_txn.platform_fee}, NetPayout={payment_txn.net_payout}, '
                            f'MpesaID={payment_txn.mpesa_receipt_number}, Status={payment_txn.status}'
                        )
                    )

                    SellerNotification.objects.get_or_create(
                        fisherman=payment_txn.fisherman,
                        buyer=order.customer,
                        order=order,
                        payment_transaction=payment_txn,
                        defaults={
                            'fish_item': payment_txn.order_item.fish_name,
                            'weight_kg': payment_txn.weight_kg,
                            'total_amount': payment_txn.amount,
                            'net_earnings': payment_txn.net_payout,
                            'receipt_number': payment_txn.mpesa_receipt_number,
                            'message': (
                                f'Payment received from {order.customer.username} for {payment_txn.order_item.fish_name}. '
                                f'{payment_txn.weight_kg}kg, KES {payment_txn.amount}, '
                                f'net KES {payment_txn.net_payout}, receipt {payment_txn.mpesa_receipt_number}.'
                            ),
                        }
                    )
                    PlatformFeeLog.objects.get_or_create(
                        order=order,
                        payment_transaction=payment_txn,
                        defaults={
                            'fisherman': payment_txn.fisherman,
                            'fee_amount': payment_txn.platform_fee,
                            'gross_amount': payment_txn.amount,
                            'net_amount': payment_txn.net_payout,
                        }
                    )

                if payment_txn.b2c_status not in ['SUCCESS', 'PENDING']:
                    payout_phone = None
                    try:
                        fisher_profile = payment_txn.fisherman.fisherman_profile
                        payout_phone = fisher_profile.mpesa_phone or fisher_profile.phone or payment_txn.fisherman.phone
                    except FishermanProfile.DoesNotExist:
                        payout_phone = payment_txn.fisherman.phone

                    if payout_phone:
                        if payout_phone.startswith('0'):
                            payout_phone = '254' + payout_phone[1:]
                        elif not payout_phone.startswith('254'):
                            payout_phone = '254' + payout_phone

                    payout_amount = payment_txn.net_payout
                    if payout_amount and payout_amount > 0 and payout_phone:
                        b2c_result = MpesaService().b2c_payment(
                            phone_number=payout_phone,
                            amount=payout_amount,
                            remarks=f"Payout for Order #{order.order_number}"
                        )
                        if b2c_result.get('success'):
                            payment_txn.b2c_status = 'PENDING'
                            payment_txn.b2c_conversation_id = b2c_result.get('conversation_id', '')
                            payment_txn.b2c_originator_conversation_id = b2c_result.get('originator_conversation_id', '')
                            payment_txn.b2c_response_code = b2c_result.get('response_code', '')
                            payment_txn.b2c_result_desc = 'Payout requested'
                        else:
                            payment_txn.b2c_status = 'FAILED'
                            payment_txn.b2c_result_desc = b2c_result.get('error', 'B2C payout failed')
                        payment_txn.b2c_attempted_at = timezone.now()
                        payment_txn.save(update_fields=[
                            'b2c_status',
                            'b2c_conversation_id',
                            'b2c_originator_conversation_id',
                            'b2c_response_code',
                            'b2c_result_desc',
                            'b2c_attempted_at',
                            'updated_at',
                        ])
                    else:
                        payment_txn.b2c_status = 'FAILED'
                        payment_txn.b2c_result_desc = 'Missing payout phone or invalid payout amount'
                        payment_txn.b2c_attempted_at = timezone.now()
                        payment_txn.save(update_fields=['b2c_status', 'b2c_result_desc', 'b2c_attempted_at', 'updated_at'])

                pending_count = order.transactions.filter(status='PENDING').count()
                failed_count = order.transactions.filter(status='FAILED').count()
                if pending_count == 0 and failed_count == 0:
                    if order.status not in ['FULLY_PAID', 'DELIVERY_IN_PROGRESS', 'DELIVERED']:
                        order.mark_as_paid(transaction_id=payment_txn.transaction_id)
                        order.status = 'DELIVERY_IN_PROGRESS'
                        order.save(update_fields=['status', 'updated_at'])
                    if order.fulfillment_method == 'pickup':
                        Delivery.objects.update_or_create(
                            order=order,
                            defaults={
                                'fisherman': payment_txn.fisherman,
                                'status': 'ASSIGNED',
                                'updated_by': payment_txn.fisherman,
                            }
                        )
                    else:
                        Delivery.objects.update_or_create(
                            order=order,
                            defaults={
                                'fisherman': payment_txn.fisherman,
                                'status': 'ASSIGNED',
                                'updated_by': payment_txn.fisherman,
                            }
                        )
                    return JsonResponse({'status': 'success', 'message': 'Payment confirmed. Order is paid.'})

                if order.status == 'PENDING':
                    order.status = 'PAID'
                    order.save(update_fields=['status', 'updated_at'])
                return JsonResponse({'status': 'success', 'message': 'Payment entry confirmed.'})

            # Failed / cancelled callback
            payment_txn.status = 'FAILED'
            payment_txn.result_code = normalized_result_code
            payment_txn.result_desc = result.get('result_desc', '')
            payment_txn.save(update_fields=['status', 'result_code', 'result_desc', 'updated_at'])

            if order.transactions.filter(status='FAILED').exists():
                order.status = 'FAILED'
                order.save(update_fields=['status', 'updated_at'])

            if payment_txn.order_item:
                FishTransactionLog.objects.create(
                    fish=payment_txn.order_item.fish,
                    action='STOCK_RELEASED',
                    user=order.customer,
                    weight_change=payment_txn.order_item.weight_kg,
                    notes=f'Stock released due to payment failure for Order #{order.order_number}'
                )
            return JsonResponse({'status': 'failed', 'message': result.get('result_desc')})
    
    except Exception as e:
        logger.exception('Error processing M-Pesa callback')
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)


@csrf_exempt
def mpesa_b2c_result(request):
    """Handle M-Pesa B2C result callback."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Invalid method'}, status=400)
    try:
        raw_data = request.body.decode('utf-8')
        logger.info('M-Pesa B2C result payload: %s', raw_data)
        data = json.loads(raw_data or '{}')
        result = data.get('Result') or data.get('result') or {}

        originator_id = result.get('OriginatorConversationID') or result.get('originatorConversationID')
        conversation_id = result.get('ConversationID') or result.get('conversationID')
        result_code_raw = result.get('ResultCode')
        result_desc = result.get('ResultDesc', '')
        transaction_id = result.get('TransactionID', '')

        try:
            result_code = int(result_code_raw)
        except (TypeError, ValueError):
            result_code = -1

        with transaction.atomic():
            payment_txn = PaymentTransaction.objects.select_for_update().filter(
                models.Q(b2c_originator_conversation_id=originator_id) |
                models.Q(b2c_conversation_id=conversation_id)
            ).first()
            if not payment_txn:
                logger.error('B2C result transaction not found for originator=%s conversation=%s', originator_id, conversation_id)
                return JsonResponse({'status': 'error', 'message': 'Transaction not found'}, status=404)

            if payment_txn.b2c_status in ['SUCCESS', 'FAILED']:
                return JsonResponse({'status': 'success', 'message': 'Already processed'})

            if result_code == 0:
                payment_txn.b2c_status = 'SUCCESS'
            else:
                payment_txn.b2c_status = 'FAILED'

            payment_txn.b2c_response_code = str(result_code_raw or '')
            payment_txn.b2c_result_desc = result_desc or payment_txn.b2c_result_desc
            payment_txn.b2c_transaction_id = transaction_id or payment_txn.b2c_transaction_id
            payment_txn.save(update_fields=[
                'b2c_status',
                'b2c_response_code',
                'b2c_result_desc',
                'b2c_transaction_id',
                'updated_at',
            ])
        return JsonResponse({'status': 'success'})
    except Exception:
        logger.exception('Error processing M-Pesa B2C result callback')
        return JsonResponse({'status': 'error', 'message': 'Server error'}, status=500)


@csrf_exempt
def mpesa_b2c_timeout(request):
    """Handle M-Pesa B2C timeout callback."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Invalid method'}, status=400)
    try:
        raw_data = request.body.decode('utf-8')
        logger.info('M-Pesa B2C timeout payload: %s', raw_data)
        data = json.loads(raw_data or '{}')
        result = data.get('Result') or data.get('result') or {}
        originator_id = result.get('OriginatorConversationID') or result.get('originatorConversationID')
        conversation_id = result.get('ConversationID') or result.get('conversationID')

        with transaction.atomic():
            payment_txn = PaymentTransaction.objects.select_for_update().filter(
                models.Q(b2c_originator_conversation_id=originator_id) |
                models.Q(b2c_conversation_id=conversation_id)
            ).first()
            if not payment_txn:
                logger.error('B2C timeout transaction not found for originator=%s conversation=%s', originator_id, conversation_id)
                return JsonResponse({'status': 'error', 'message': 'Transaction not found'}, status=404)

            if payment_txn.b2c_status in ['SUCCESS', 'FAILED', 'TIMEOUT']:
                return JsonResponse({'status': 'success', 'message': 'Already processed'})

            payment_txn.b2c_status = 'TIMEOUT'
            payment_txn.b2c_result_desc = 'B2C timeout'
            payment_txn.save(update_fields=['b2c_status', 'b2c_result_desc', 'updated_at'])
        return JsonResponse({'status': 'success'})
    except Exception:
        logger.exception('Error processing M-Pesa B2C timeout callback')
        return JsonResponse({'status': 'error', 'message': 'Server error'}, status=500)


@login_required
def order_detail(request, order_number):
    """Display order details"""
    order = get_object_or_404(Order, order_number=order_number, customer=request.user)
    items = order.items.select_related('fish').all()
    
    # Get delivery info if exists
    delivery = None
    if order.status in ['READY', 'READY_FOR_PICKUP', 'DELIVERY_IN_PROGRESS', 'OUT_FOR_DELIVERY', 'DELIVERED']:
        try:
            delivery = order.delivery
        except Delivery.DoesNotExist:
            pass
    
    # Get payment transactions
    transactions = order.transactions.all()
    
    context = {
        'order': order,
        'items': items,
        'delivery': delivery,
        'transactions': transactions,
    }
    return render(request, 'fishing/order_detail.html', context)


@login_required
def order_list(request):
    """Display user's orders"""
    orders = Order.objects.filter(customer=request.user).order_by('-created_at')
    
    # Filter by status
    status_filter = request.GET.get('status')
    if status_filter:
        orders = orders.filter(status=status_filter)
    
    # Pagination
    paginator = Paginator(orders, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    context = {
        'page_obj': page_obj,
        'status_filter': status_filter,
    }
    return render(request, 'fishing/order_list.html', context)


# Fisherman Views
@login_required
def fisherman_dashboard(request):
    """Fisherman dashboard with sales overview"""
    if request.user.role != 'fisherman':
        messages.error(request, 'Access denied. Fisherman account required.')
        return redirect('users:profile')
    
    # Get fisherman profile
    try:
        profile = request.user.fisherman_profile
    except FishermanProfile.DoesNotExist:
        messages.warning(request, 'Please complete your fisherman profile.')
        return redirect('users:edit_profile')
    
    # Get fish listings
    fish_listings = Fish.objects.filter(fisherman=request.user).order_by('-created_at')
    available_fish = fish_listings.filter(status='available')
    sold_fish = fish_listings.filter(status='sold')
    
    # Get orders containing this fisherman's fish
    from fishing.models import OrderItem
    my_order_items = OrderItem.objects.filter(fisherman=request.user).select_related('order')
    
    # One sale per seller-owned line, even when payment attempts were retried.
    # Exclude legacy order-level transactions, which cannot identify a seller's line.
    buyer_paid = PaymentTransaction.objects.filter(
        order_item_id=models.OuterRef('pk'),
        order_id=models.OuterRef('order_id'),
        fisherman=request.user,
        status='COMPLETED',
    )
    periods = {'7': 'Last 7 days', '30': 'Last 30 days', '90': 'Last 90 days', 'all': 'All time'}
    period = request.GET.get('period', 'all')
    if period not in periods:
        period = 'all'
    now = timezone.now()
    paid_items = my_order_items.filter(
        models.Exists(buyer_paid), order__created_at__lte=now
    )
    if period != 'all':
        paid_items = paid_items.filter(
            order__created_at__gte=now - timedelta(days=int(period))
        )
    totals = paid_items.aggregate(
        count=Count('pk'), weight=Sum('weight_kg'), gross=Sum('total_price')
    )
    fish_type_labels = dict(Fish.FISH_TYPE_CHOICES)
    top_fish = list(
        paid_items.values('fish_type')
        .annotate(item_count=Count('pk'), weight=Sum('weight_kg'))
        .order_by('-weight', 'fish_type')[:5]
    )
    for row in top_fish:
        row['label'] = fish_type_labels.get(row['fish_type'], 'Unclassified')
    payout_success_count = paid_items.filter(
        models.Exists(buyer_paid.filter(b2c_status='SUCCESS'))
    ).count()
    total_items_sold = totals['weight'] or Decimal('0.00')
    pending_orders = my_order_items.filter(order__status__in=['PAID', 'FULLY_PAID', 'DELIVERY_IN_PROGRESS'], fulfillment_status='PENDING').count()
    
    # Recent orders
    recent_orders = my_order_items.order_by('-order__created_at')[:10]
    notifications = SellerNotification.objects.filter(fisherman=request.user).order_by('-created_at')[:10]
    unread_notifications_count = SellerNotification.objects.filter(fisherman=request.user, is_read=False).count()
    approval_request = ChairmanApprovalRequest.objects.filter(fisherman=request.user).first()
    
    context = {
        'profile': profile,
        'fish_listings': fish_listings,
        'available_fish': available_fish,
        'sold_fish': sold_fish,
        'my_order_items': my_order_items,
        'recent_orders': recent_orders,
        'paid_item_count': totals['count'],
        'gross_paid_sales': totals['gross'] or Decimal('0.00'),
        'top_fish': top_fish,
        'analytics_period': period,
        'analytics_periods': periods.items(),
        'payout_success_count': payout_success_count,
        'payout_unconfirmed_count': totals['count'] - payout_success_count,
        'total_items_sold': total_items_sold,
        'pending_orders': pending_orders,
        'notifications': notifications,
        'unread_notifications_count': unread_notifications_count,
        'approval_request': approval_request,
    }
    return render(request, 'fishing/fisherman_dashboard.html', context)


@login_required
def my_fish_listing(request):
    """List all fish listings by fisherman"""
    if request.user.role != 'fisherman':
        messages.error(request, 'Access denied. Fisherman account required.')
        return redirect('users:profile')
    
    fish_listings = Fish.objects.filter(fisherman=request.user).order_by('-created_at')
    
    # Pagination
    paginator = Paginator(fish_listings, 12)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    context = {
        'page_obj': page_obj,
    }
    return render(request, 'fishing/my_fish_listing.html', context)


@login_required
def add_fish(request):
    """Add new fish listing"""
    if request.user.role != 'fisherman':
        messages.error(request, 'Access denied. Fisherman account required.')
        return redirect('users:profile')
    try:
        fisher_profile = request.user.fisherman_profile
    except FishermanProfile.DoesNotExist:
        messages.error(request, 'Complete fisherman profile first.')
        return redirect('users:edit_profile')
    if not fisher_profile.chairman_approved:
        messages.error(request, 'Your listing access is pending Lake Chairman approval.')
        return redirect('users:profile')
    
    if request.method == 'POST':
        try:
            uploaded_image = request.FILES.get('image')
            if uploaded_image:
                uploaded_image = _process_image(uploaded_image)

            fish = Fish.objects.create(
                fisherman=request.user,
                name=request.POST.get('name'),
                fish_type=request.POST.get('fish_type'),
                description=request.POST.get('description', ''),
                image=uploaded_image,
                price_per_kg=request.POST.get('price_per_kg'),
                available_weight=request.POST.get('available_weight'),
                catch_date=request.POST.get('catch_date'),
                location=request.POST.get('location', ''),
                is_organic='is_organic' in request.POST,
                is_frozen='is_frozen' in request.POST,
                preparation_notes=request.POST.get('preparation_notes', ''),
            )
            
            # Log transaction
            FishTransactionLog.objects.create(
                fish=fish,
                action='LISTED',
                user=request.user,
                notes=f'Listed {fish.available_weight}kg of {fish.name}'
            )
            
            messages.success(request, f'Listed {fish.name} for sale!')
            return redirect('fishing:my_fish_listing')
        except Exception as e:
            messages.error(request, f'Error listing fish: {str(e)}')
    
    context = {
        'fish_types': Fish.FISH_TYPE_CHOICES,
    }
    return render(request, 'fishing/add_fish.html', context)


@login_required
def edit_fish(request, fish_id):
    """Edit fish listing"""
    fish = get_object_or_404(Fish, id=fish_id, fisherman=request.user)
    
    if request.method == 'POST':
        old_weight = fish.available_weight
        uploaded_image = request.FILES.get('image')
        remove_image = request.POST.get('remove_image') == 'on'
        if uploaded_image:
            uploaded_image = _process_image(uploaded_image)
        
        fish.name = request.POST.get('name')
        fish.fish_type = request.POST.get('fish_type')
        fish.description = request.POST.get('description', '')
        fish.price_per_kg = request.POST.get('price_per_kg')
        fish.available_weight = request.POST.get('available_weight')
        fish.catch_date = request.POST.get('catch_date')
        fish.location = request.POST.get('location', '')
        fish.is_organic = 'is_organic' in request.POST
        fish.is_frozen = 'is_frozen' in request.POST
        fish.preparation_notes = request.POST.get('preparation_notes', '')
        if remove_image and fish.image:
            fish.image.delete(save=False)
            fish.image = None
        if uploaded_image:
            fish.image = uploaded_image
        fish.save()
        
        # Log changes
        weight_change = float(fish.available_weight) - float(old_weight)
        FishTransactionLog.objects.create(
            fish=fish,
            action='STOCK_ADJUSTED',
            user=request.user,
            weight_change=weight_change,
            notes=f'Updated listing for {fish.name}'
        )
        
        messages.success(request, f'Updated {fish.name}!')
        return redirect('fishing:my_fish_listing')
    
    context = {
        'fish': fish,
        'fish_types': Fish.FISH_TYPE_CHOICES,
    }
    return render(request, 'fishing/edit_fish.html', context)


@login_required
def delete_fish(request, fish_id):
    """Delete fish listing"""
    fish = get_object_or_404(Fish, id=fish_id, fisherman=request.user)
    
    if request.method == 'POST':
        fish_name = fish.name
        weight = fish.available_weight
        fish.delete()
        
        FishTransactionLog.objects.create(
            fish=None,
            action='DELETED',
            user=request.user,
            weight_change=weight,
            notes=f'Deleted listing for {fish_name}'
        )
        
        messages.success(request, f'Deleted {fish_name}.')
        return redirect('fishing:my_fish_listing')
    
    context = {'fish': fish}
    return render(request, 'fishing/delete_fish.html', context)


@login_required
def order_fulfillment(request):
    """View and fulfill orders containing fisherman's fish"""
    if request.user.role != 'fisherman':
        messages.error(request, 'Access denied. Fisherman account required.')
        return redirect('users:profile')
    
    from fishing.models import OrderItem
    order_items = OrderItem.objects.filter(
        fisherman=request.user,
        order__status__in=['PAID', 'FULLY_PAID', 'DELIVERY_IN_PROGRESS', 'PROCESSING', 'READY', 'READY_FOR_PICKUP']
    ).select_related('order', 'fish').order_by('-order__created_at')
    
    # Group by order
    orders_by_number = {}
    for item in order_items:
        if item.order.order_number not in orders_by_number:
            orders_by_number[item.order.order_number] = {
                'order': item.order,
                'items': [],
                'items_count': 0,
                'total_weight': 0,
            }
        orders_by_number[item.order.order_number]['items'].append(item)
        orders_by_number[item.order.order_number]['items_count'] += 1
        orders_by_number[item.order.order_number]['total_weight'] += float(item.weight_kg)
    
    context = {
        'orders_by_number': orders_by_number,
    }
    return render(request, 'fishing/order_fulfillment.html', context)


@login_required
def update_order_status(request, order_number, item_id):
    """Update fulfillment status of an order item"""
    if request.user.role != 'fisherman':
        messages.error(request, 'Access denied. Fisherman account required.')
        return redirect('users:profile')
    
    from fishing.models import OrderItem
    item = get_object_or_404(
        OrderItem, 
        id=item_id, 
        order__order_number=order_number,
        fisherman=request.user
    )
    
    if request.method == 'POST':
        new_status = request.POST.get('status')
        if new_status not in ['PENDING', 'READY', 'DELIVERED']:
            messages.error(request, 'Invalid status update.')
            return redirect('fishing:order_fulfillment')
        item.fulfillment_status = new_status
        item.save()
        
        # Update main order status if all items are ready
        order = item.order
        all_items = order.items.all()
        if all(item.fulfillment_status in ['READY', 'DELIVERED'] for item in all_items):
            order.status = 'READY_FOR_PICKUP' if order.fulfillment_method == 'pickup' else 'DELIVERY_IN_PROGRESS'
            order.save(update_fields=['status', 'updated_at'])
            
            # Create delivery record
            delivery_obj, _ = Delivery.objects.get_or_create(
                order=order,
                defaults={
                    'fisherman': request.user,
                    'status': 'ASSIGNED',
                    'updated_by': request.user,
                }
            )
            previous_status = delivery_obj.status
            delivery_obj.status = 'ASSIGNED'
            delivery_obj.updated_by = request.user
            delivery_obj.save(update_fields=['status', 'updated_by', 'updated_at'])
            DeliveryAuditLog.objects.create(
                delivery=delivery_obj,
                order=order,
                updated_by=request.user,
                previous_status=previous_status,
                new_status=delivery_obj.status,
                notes='Order prepared by fisherman',
            )
        
        messages.success(request, f'Updated status for order item.')
        return redirect('fishing:order_fulfillment')
    
    context = {'item': item}
    return render(request, 'fishing/update_order_status.html', context)


# Customer Dashboard
@login_required
def customer_dashboard(request):
    """Customer dashboard with order history"""
    if request.user.role != 'customer':
        messages.error(request, 'Access denied. Customer account required.')
        return redirect('users:profile')
    
    # Get customer profile
    try:
        profile = request.user.customer_profile
    except CustomerProfile.DoesNotExist:
        messages.warning(request, 'Please complete your customer profile.')
        return redirect('users:edit_profile')
    
    # Get orders
    orders = Order.objects.filter(customer=request.user).order_by('-created_at')
    
    # Recent orders
    recent_orders = orders[:5]
    
    # Stats
    total_orders = orders.count()
    pending_orders = orders.filter(status__in=['PENDING', 'PAID', 'FULLY_PAID', 'DELIVERY_IN_PROGRESS', 'PROCESSING']).count()
    completed_orders = orders.filter(status='DELIVERED').count()
    
    notifications = UserNotification.objects.filter(user=request.user)[:5]
    unread_notifications = UserNotification.objects.filter(user=request.user, is_read=False).count()

    context = {
        'profile': profile,
        'recent_orders': recent_orders,
        'total_orders': total_orders,
        'pending_orders': pending_orders,
        'completed_orders': completed_orders,
        'notifications': notifications,
        'unread_notifications': unread_notifications,
    }
    return render(request, 'fishing/customer_dashboard.html', context)


@login_required
def admin_dashboard(request):
    if not request.user.is_staff and request.user.role != 'admin':
        messages.error(request, 'Access denied. Admin role required.')
        return redirect('users:profile')

    user_counts = {
        'fishermen': User.objects.filter(role='fisherman').count(),
        'customers': User.objects.filter(role='customer').count(),
        'delivery': User.objects.filter(role='delivery').count(),
        'chairmen': User.objects.filter(role='chairman').count(),
    }

    orders = Order.objects.order_by('-created_at')[:5]
    deliveries = Delivery.objects.order_by('-updated_at')[:5]
    total_orders = Order.objects.count()
    pending_orders = Order.objects.filter(status__in=['PENDING', 'PAID', 'FULLY_PAID', 'DELIVERY_IN_PROGRESS', 'PROCESSING']).count()
    delivery_counts = {
        'assigned': Delivery.objects.filter(assigned_agent__isnull=False).count(),
        'unassigned': Delivery.objects.filter(assigned_agent__isnull=True).count(),
        'completed': Delivery.objects.filter(status='DELIVERED').count(),
    }

    context = {
        'user_counts': user_counts,
        'total_orders': total_orders,
        'pending_orders': pending_orders,
        'orders': orders,
        'deliveries': deliveries,
        'delivery_counts': delivery_counts,
        'title': 'Admin Dashboard',
    }
    return render(request, 'fishing/admin_dashboard.html', context)


@login_required
def delivery_tracking(request, order_number):
    """Track delivery status"""
    order = get_object_or_404(Order, order_number=order_number, customer=request.user)
    
    if order.fulfillment_method != 'delivery':
        messages.error(request, 'This order is not for delivery.')
        return redirect('fishing:order_detail', order_number=order_number)
    
    try:
        delivery = order.delivery
    except Delivery.DoesNotExist:
        delivery = None
    
    context = {
        'order': order,
        'delivery': delivery,
        'audit_logs': delivery.audit_logs.all() if delivery else [],
    }
    return render(request, 'fishing/delivery_tracking.html', context)


@login_required
def confirm_delivery(request, order_number):
    """Customer confirms delivery received"""
    order = get_object_or_404(Order, order_number=order_number, customer=request.user)
    
    if request.method == 'POST':
        order.status = 'DELIVERED'
        order.save(update_fields=['status', 'updated_at'])
        
        try:
            delivery = order.delivery
            previous_status = delivery.status
            delivery.status = 'DELIVERED'
            delivery.actual_delivery = timezone.now()
            delivery.updated_by = request.user
            if not delivery.confirmation_code:
                delivery.confirmation_code = request.POST.get('confirmation_code', '').strip()
            delivery.save(update_fields=['status', 'actual_delivery', 'updated_by', 'updated_at', 'confirmation_code'])
            DeliveryAuditLog.objects.create(
                delivery=delivery,
                order=order,
                updated_by=request.user,
                previous_status=previous_status,
                new_status='DELIVERED',
                notes='Customer confirmed delivery',
            )
            UserNotification.objects.create(
                user=order.customer,
                order=order,
                notification_type='DELIVERY',
                message=f'Order #{order.order_number} marked as delivered.'
            )
        except Delivery.DoesNotExist:
            pass
        
        messages.success(request, 'Thank you! Delivery confirmed.')
        return redirect('fishing:order_detail', order_number=order_number)
    
    context = {'order': order}
    return render(request, 'fishing/confirm_delivery.html', context)


@login_required
def delivery_dashboard(request):
    if not _is_delivery_user(request.user):
        messages.error(request, 'Access denied. Delivery role required.')
        return redirect('users:profile')

    assigned_deliveries = Delivery.objects.filter(
        assigned_agent=request.user
    ).select_related('order', 'fisherman', 'assigned_agent', 'order__customer', 'order__pickup_point').order_by('-updated_at')

    unassigned_deliveries = Delivery.objects.filter(
        assigned_agent__isnull=True,
        status__in=['ASSIGNED', 'PICKED_UP', 'IN_TRANSIT']
    ).select_related('order', 'fisherman', 'order__customer', 'order__pickup_point').order_by('-updated_at')

    def build_delivery_card(delivery):
        order = delivery.order
        fisherman = delivery.fisherman
        if fisherman is None:
            first_item = order.items.select_related('fisherman').first()
            fisherman = first_item.fisherman if first_item else None
        pickup_location = None
        if order.pickup_point:
            pickup_location = order.pickup_point.general_location
        elif fisherman:
            try:
                pickup_location = fisherman.fisherman_profile.landing_site or fisherman.location
            except Exception:
                pickup_location = fisherman.location
        return {
            'delivery': delivery,
            'order': order,
            'customer': order.customer,
            'fisherman': fisherman,
            'pickup_location': pickup_location or 'Not set',
            'payment_confirmed': _order_payment_confirmed(order),
        }

    assigned_cards = [build_delivery_card(d) for d in assigned_deliveries]
    unassigned_cards = [build_delivery_card(d) for d in unassigned_deliveries]

    context = {
        'assigned_deliveries': assigned_cards,
        'unassigned_deliveries': unassigned_cards,
        'total_assigned': assigned_deliveries.count(),
        'completed_deliveries': assigned_deliveries.filter(status='DELIVERED').count(),
        'pending_deliveries': assigned_deliveries.filter(status__in=['ASSIGNED', 'PICKED_UP', 'IN_TRANSIT']).count(),
        'failed_deliveries': assigned_deliveries.filter(status='FAILED').count(),
    }
    return render(request, 'fishing/delivery_dashboard.html', context)


@login_required
@require_http_methods(['POST'])
def delivery_claim(request, order_number):
    if not _is_delivery_user(request.user):
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)

    order = get_object_or_404(Order, order_number=order_number)
    delivery = get_object_or_404(Delivery, order=order)
    if delivery.assigned_agent and not (request.user.is_staff or request.user.role == 'admin'):
        return JsonResponse({'success': False, 'error': 'Already assigned'}, status=400)

    previous_status = delivery.status
    delivery.assigned_agent = request.user
    delivery.updated_by = request.user
    delivery.save(update_fields=['assigned_agent', 'updated_by', 'updated_at'])

    DeliveryAuditLog.objects.create(
        delivery=delivery,
        order=order,
        updated_by=request.user,
        previous_status=previous_status,
        new_status=delivery.status,
        notes='Delivery assigned to agent',
    )
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'success': True})
    messages.success(request, f'Assigned delivery for order {order.order_number}.')
    return redirect('fishing:delivery_dashboard')


@login_required
def manage_pickup_points(request):
    """Create and manage startup pickup points."""
    if request.user.role not in ['fisherman', 'delivery', 'admin'] and not request.user.is_staff:
        messages.error(request, 'Access denied.')
        return redirect('fishing:marketplace')

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        general_location = request.POST.get('general_location', '').strip()
        contact_person = request.POST.get('contact_person', '').strip()
        phone_number = request.POST.get('phone_number', '').strip()
        latitude = request.POST.get('latitude', '').strip()
        longitude = request.POST.get('longitude', '').strip()

        if not name or not general_location or not contact_person or not phone_number:
            messages.error(request, 'Please fill all required pickup point fields.')
            return redirect('fishing:manage_pickup_points')

        point = PickupPoint(
            name=name,
            general_location=general_location,
            contact_person=contact_person,
            phone_number=phone_number,
        )
        if latitude:
            try:
                point.latitude = Decimal(latitude)
            except Exception:
                messages.error(request, 'Invalid latitude value.')
                return redirect('fishing:manage_pickup_points')
        if longitude:
            try:
                point.longitude = Decimal(longitude)
            except Exception:
                messages.error(request, 'Invalid longitude value.')
                return redirect('fishing:manage_pickup_points')
        point.save()
        messages.success(request, f'Pickup point "{point.name}" added.')
        return redirect('fishing:manage_pickup_points')

    points = PickupPoint.objects.all().order_by('name')
    return render(request, 'fishing/manage_pickup_points.html', {'pickup_points': points})


@login_required
@require_http_methods(['POST'])
def request_chairman_approval(request):
    if request.user.role != 'fisherman':
        messages.error(request, 'Access denied.')
        return redirect('users:profile')

    try:
        profile = request.user.fisherman_profile
    except FishermanProfile.DoesNotExist:
        messages.error(request, 'Complete your fisherman profile first.')
        return redirect('users:edit_profile')

    notes = request.POST.get('notes', '').strip()
    landing_site = (profile.landing_site or '').strip()
    if not landing_site:
        messages.error(request, 'Set your landing site in profile before requesting chairman approval.')
        return redirect('users:edit_profile')

    approval_request, created = ChairmanApprovalRequest.objects.get_or_create(
        fisherman=request.user,
        defaults={'notes': notes, 'status': 'PENDING'}
    )
    if not created:
        approval_request.status = 'PENDING'
        approval_request.notes = notes
        approval_request.reviewed_at = None
        approval_request.reviewed_by = None
        approval_request.save(update_fields=['status', 'notes', 'reviewed_at', 'reviewed_by'])

    if profile.chairman_approved:
        profile.chairman_approved = False
        profile.chairman_name = ''
        profile.save(update_fields=['chairman_approved', 'chairman_name', 'updated_at'])

    chair_count = BeachChairmanProfile.objects.filter(beach_name__iexact=landing_site).count()
    if chair_count:
        messages.success(request, f'Chairman approval request submitted for {landing_site}.')
    else:
        messages.warning(request, f'Request submitted, but no chairman profile is assigned to {landing_site} yet.')
    return redirect('fishing:fisherman_dashboard')


@login_required
def chairman_approval_queue(request):
    if request.user.role not in ['chairman', 'delivery', 'admin'] and not request.user.is_staff:
        messages.error(request, 'Access denied.')
        return redirect('fishing:marketplace')

    pending_requests = ChairmanApprovalRequest.objects.filter(status='PENDING').select_related(
        'fisherman', 'fisherman__fisherman_profile'
    )
    recent_requests = ChairmanApprovalRequest.objects.exclude(status='PENDING').select_related(
        'fisherman', 'reviewed_by'
    )
    chairman_profile = None
    if request.user.role == 'chairman':
        try:
            chairman_profile = request.user.chairman_profile
        except BeachChairmanProfile.DoesNotExist:
            messages.error(request, 'Complete your Beach Chairman profile first.')
            return redirect('users:edit_profile')
        beach_name = (chairman_profile.beach_name or '').strip()
        pending_requests = pending_requests.filter(fisherman__fisherman_profile__landing_site__iexact=beach_name)
        recent_requests = recent_requests.filter(fisherman__fisherman_profile__landing_site__iexact=beach_name)

    grouped = defaultdict(list)
    fishermen = FishermanProfile.objects.select_related('user').order_by('landing_site', 'user__username')
    for fp in fishermen:
        beach = (fp.landing_site or 'Unspecified').strip() or 'Unspecified'
        if chairman_profile and beach.lower() != (chairman_profile.beach_name or '').strip().lower():
            continue
        grouped[beach].append(fp)

    return render(request, 'fishing/chairman_approval_queue.html', {
        'pending_requests': pending_requests,
        'recent_requests': recent_requests[:30],
        'chairman_profile': chairman_profile,
        'grouped_fishermen': dict(grouped),
    })


@login_required
@require_http_methods(['POST'])
def review_chairman_approval(request, request_id):
    if request.user.role not in ['chairman', 'delivery', 'admin'] and not request.user.is_staff:
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)

    approval_request = get_object_or_404(
        ChairmanApprovalRequest.objects.select_related('fisherman', 'fisherman__fisherman_profile'),
        id=request_id
    )
    action = request.POST.get('action')
    notes = request.POST.get('notes', '').strip()
    if action not in ['approve', 'reject']:
        messages.error(request, 'Invalid action.')
        return redirect('fishing:chairman_approval_queue')

    profile = getattr(approval_request.fisherman, 'fisherman_profile', None)
    if not profile:
        messages.error(request, 'Fisherman profile not found.')
        return redirect('fishing:chairman_approval_queue')
    if request.user.role == 'chairman':
        try:
            chair_profile = request.user.chairman_profile
        except BeachChairmanProfile.DoesNotExist:
            messages.error(request, 'Complete your Beach Chairman profile first.')
            return redirect('users:edit_profile')
        if (profile.landing_site or '').strip().lower() != (chair_profile.beach_name or '').strip().lower():
            messages.error(request, 'You can only review requests from your assigned beach.')
            return redirect('fishing:chairman_approval_queue')

    approval_request.status = 'APPROVED' if action == 'approve' else 'REJECTED'
    approval_request.notes = notes
    approval_request.reviewed_at = timezone.now()
    approval_request.reviewed_by = request.user
    approval_request.save(update_fields=['status', 'notes', 'reviewed_at', 'reviewed_by'])

    if action == 'approve':
        profile.chairman_approved = True
        profile.chairman_name = request.user.full_name or request.user.username
        messages.success(request, f'Approved {approval_request.fisherman.username}.')
    else:
        profile.chairman_approved = False
        profile.chairman_name = ''
        messages.success(request, f'Rejected {approval_request.fisherman.username}.')
    profile.save(update_fields=['chairman_approved', 'chairman_name', 'updated_at'])
    return redirect('fishing:chairman_approval_queue')


@login_required
@require_http_methods(['POST'])
def mark_notification_read(request, notification_id):
    if request.user.role != 'fisherman':
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)
    notification = get_object_or_404(SellerNotification, id=notification_id, fisherman=request.user)
    notification.is_read = True
    notification.save(update_fields=['is_read'])
    return JsonResponse({'success': True})


@login_required
@require_http_methods(['GET'])
def api_seller_notifications(request):
    if request.user.role != 'fisherman':
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)
    notifications = SellerNotification.objects.filter(fisherman=request.user).order_by('-created_at')[:5]
    payload = [
        {
            'id': note.id,
            'order_number': note.order.order_number,
            'fish_item': note.fish_item,
            'weight_kg': str(note.weight_kg),
            'total_amount': str(note.total_amount),
            'net_earnings': str(note.net_earnings),
            'receipt_number': note.receipt_number,
            'buyer': note.buyer.username if note.buyer else 'Customer',
            'timestamp': note.created_at.isoformat(),
            'is_read': note.is_read,
        }
        for note in notifications
    ]
    unread_count = SellerNotification.objects.filter(fisherman=request.user, is_read=False).count()
    return JsonResponse({'success': True, 'unread_count': unread_count, 'notifications': payload})


@login_required
@require_http_methods(['GET'])
def pickup_points_api(request):
    """Return pickup points; optionally sorted by approximate distance if user location is provided."""
    latitude = request.GET.get('lat')
    longitude = request.GET.get('lng')
    points = PickupPoint.objects.all()
    payload = []
    for point in points:
        payload.append({
            'id': point.id,
            'name': point.name,
            'general_location': point.general_location,
            'contact_person': point.contact_person,
            'phone_number': point.phone_number,
            'latitude': float(point.latitude) if point.latitude is not None else None,
            'longitude': float(point.longitude) if point.longitude is not None else None,
        })
    # Optional location is accepted for clients that request user consent on device.
    if latitude and longitude:
        try:
            lat = float(latitude)
            lng = float(longitude)
            for point in payload:
                if point['latitude'] is not None and point['longitude'] is not None:
                    point['distance_hint'] = abs(lat - point['latitude']) + abs(lng - point['longitude'])
                else:
                    point['distance_hint'] = 999999
            payload = sorted(payload, key=lambda p: p['distance_hint'])
        except ValueError:
            pass
    return JsonResponse({'pickup_points': payload})


@login_required
@require_http_methods(['POST'])
def delivery_status_update(request, order_number):
    """Delivery role updates delivery status."""
    if not _is_delivery_user(request.user):
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)

    order = get_object_or_404(Order, order_number=order_number)
    delivery = get_object_or_404(Delivery, order=order)
    if delivery.assigned_agent and delivery.assigned_agent != request.user and not (request.user.is_staff or request.user.role == 'admin'):
        return JsonResponse({'success': False, 'error': 'Not assigned to this delivery'}, status=403)
    new_status = request.POST.get('status')
    if new_status not in ['ASSIGNED', 'PICKED_UP', 'IN_TRANSIT', 'DELIVERED', 'FAILED']:
        return JsonResponse({'success': False, 'error': 'Invalid status'}, status=400)

    confirmation_code = request.POST.get('confirmation_code', '').strip()
    proof_image = request.FILES.get('proof_image')

    previous_status = delivery.status
    delivery.status = new_status
    if not delivery.assigned_agent:
        delivery.assigned_agent = request.user
    delivery.updated_by = request.user
    if new_status == 'DELIVERED':
        if not confirmation_code and not proof_image and not delivery.proof_image:
            return JsonResponse({'success': False, 'error': 'Proof image or confirmation code required'}, status=400)
        if confirmation_code:
            delivery.confirmation_code = confirmation_code
        if proof_image:
            proof_image = _process_image(proof_image)
            delivery.proof_image = proof_image
        delivery.actual_delivery = timezone.now()
        order.status = 'DELIVERED'
    elif new_status == 'FAILED':
        order.status = 'FAILED'
    elif new_status == 'ASSIGNED':
        order.status = 'READY_FOR_PICKUP' if order.fulfillment_method == 'pickup' else 'DELIVERY_IN_PROGRESS'
    elif new_status == 'PICKED_UP':
        order.status = 'PICKED_UP' if order.fulfillment_method == 'pickup' else 'OUT_FOR_DELIVERY'
    elif new_status == 'IN_TRANSIT':
        order.status = 'OUT_FOR_DELIVERY'
    delivery.save(update_fields=['status', 'updated_by', 'actual_delivery', 'assigned_agent', 'proof_image', 'confirmation_code', 'updated_at'])
    order.save(update_fields=['status', 'updated_at'])

    DeliveryAuditLog.objects.create(
        delivery=delivery,
        order=order,
        updated_by=request.user,
        previous_status=previous_status,
        new_status=new_status,
        notes='Updated by delivery role',
    )
    if new_status == 'PICKED_UP':
        UserNotification.objects.create(
            user=order.customer,
            order=order,
            notification_type='DELIVERY',
            message=f'Order #{order.order_number} has been picked up and is on the way.'
        )
    elif new_status == 'DELIVERED':
        UserNotification.objects.create(
            user=order.customer,
            order=order,
            notification_type='DELIVERY',
            message=f'Order #{order.order_number} has been delivered.'
        )
    elif new_status == 'FAILED':
        admins = User.objects.filter(models.Q(role='admin') | models.Q(is_staff=True)).distinct()
        for admin_user in admins:
            UserNotification.objects.create(
                user=admin_user,
                order=order,
                notification_type='ADMIN_ALERT',
                message=f'Delivery failed for order #{order.order_number}.',
            )

    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'success': True, 'status': new_status})
    messages.success(request, f'Delivery status updated to {new_status}.')
    return redirect('fishing:delivery_dashboard')


# API Views
@login_required
@require_http_methods(['POST'])
def api_add_to_cart(request, fish_id):
    """API endpoint to add fish to cart"""
    fish = get_object_or_404(Fish, id=fish_id)
    
    try:
        weight = Decimal(str(request.POST.get('weight', '1')))
    except (ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid weight'})
    
    if weight <= Decimal('0') or weight > fish.available_weight:
        return JsonResponse({'success': False, 'error': 'Invalid weight'})
    
    cart, created = Cart.objects.get_or_create(user=request.user)
    cart_item, item_created = CartItem.objects.get_or_create(
        cart=cart,
        fish=fish,
        defaults={'weight_kg': weight}
    )
    
    if not item_created:
        cart_item.weight_kg = weight
        cart_item.save()
    
    return JsonResponse({
        'success': True,
        'cart_count': cart.get_total_items(),
        'message': f'Added {weight}kg of {fish.name} to cart'
    })


@login_required
def api_cart_count(request):
    """API endpoint to get cart count"""
    try:
        cart = Cart.objects.get(user=request.user)
        return JsonResponse({'count': cart.get_total_items()})
    except Cart.DoesNotExist:
        return JsonResponse({'count': 0})


# Landing Page
def marketplace_home(request):
    """Marketplace home page with featured fish"""
    featured_fish = []
    try:
        featured_fish = list(Fish.objects.filter(
            status='available',
            available_weight__gt=0
        ).select_related('fisherman').order_by('-created_at')[:8])
    except Exception:
        featured_fish = []
    
    context = {
        'featured_fish': featured_fish,
    }
    return render(request, 'fishing/marketplace_home.html', context)


def contact_view(request):
    if request.method == 'POST':
        form = ContactForm(request.POST, request.FILES)
        if form.is_valid():
            contact = ContactMessage.objects.create(
                name=form.cleaned_data['name'],
                email=form.cleaned_data['email'],
                phone=form.cleaned_data['phone'],
                role=form.cleaned_data['role'],
                category=form.cleaned_data['category'],
                subject=form.cleaned_data['subject'],
                message=form.cleaned_data['message'],
                attachment=form.cleaned_data['attachment'],
            )
            messages.success(request, f'Thank you! Your reference ID is #{contact.id}. We will respond within 24-48 hours.')
            return redirect('fishing:contact')
    else:
        form = ContactForm()
    
    context = {'form': form}
    return render(request, 'fishing/contact.html', context)


def faqs_view(request):
    """FAQs page view"""
    categories = FAQCategory.objects.filter(active=True).prefetch_related('faqs')
    faqs = FAQ.objects.filter(active=True).select_related('category')
    
    context = {
        'categories': categories,
        'faqs': faqs,
    }
    return render(request, 'fishing/faqs.html', context)


def help_center_view(request):
    """Help center page view"""
    featured_articles = HelpArticle.objects.filter(featured=True, active=True)[:4]
    categories = HelpArticle.objects.filter(active=True).values('category').distinct()
    
    context = {
        'featured_articles': featured_articles,
        'categories': categories,
    }
    return render(request, 'fishing/help_center.html', context)
