create table public.staff_permissions (
  user_id uuid not null references auth.users (id) on delete cascade,
  permission text not null check (permission in ('verify_payments')),
  created_at timestamptz not null default now(),
  primary key (user_id, permission)
);

alter table public.staff_permissions enable row level security;
revoke all on table public.staff_permissions
  from public, anon, authenticated, service_role;

create table public.payment_review_events (
  id bigint generated always as identity primary key,
  order_id bigint not null references public.orders (id) on delete restrict,
  reviewed_by uuid not null references auth.users (id) on delete restrict,
  outcome text not null check (outcome in ('received', 'not_received')),
  reviewed_at timestamptz not null default now()
);

create index payment_review_events_order_idx
  on public.payment_review_events (order_id, reviewed_at desc);

alter table public.payment_review_events enable row level security;
revoke all on table public.payment_review_events
  from public, anon, authenticated, service_role;

create function public.guard_cricket_payment_review()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if tg_op = 'INSERT' then
    if new.payment_status <> 'unverified'
      or new.payment_verified_by is not null
      or new.payment_verified_at is not null then
      raise exception 'New orders must start with unverified payment status';
    end if;
    return new;
  end if;

  if row(new.payment_status, new.payment_verified_by, new.payment_verified_at)
    is not distinct from
     row(old.payment_status, old.payment_verified_by, old.payment_verified_at) then
    return new;
  end if;

  if pg_catalog.current_setting('app.payment_review_authorized', true) = 'on' then
    return new;
  end if;

  if new.payment_status = 'verification_requested'
    and old.payment_status in ('unverified', 'verification_requested', 'not_received')
    and new.payment_verified_by is null
    and new.payment_verified_at is null then
    return new;
  end if;

  raise exception 'Payment results can only be recorded by the authorized review function';
end;
$$;

create trigger orders_payment_review_guard
before insert or update on public.orders
for each row execute function public.guard_cricket_payment_review();

create function public.review_order_payment(
  p_order_id bigint,
  p_payment_received boolean
)
returns text
language plpgsql
security definer
set search_path = ''
as $$
declare
  reviewer_id uuid := auth.uid();
  result_status text;
  previous_setting text;
begin
  if p_payment_received is null then
    raise exception 'A payment review outcome is required';
  end if;

  if reviewer_id is null or not exists (
    select 1
    from public.staff_permissions
    where user_id = reviewer_id
      and permission = 'verify_payments'
  ) then
    raise exception 'The current user is not authorized to review payments';
  end if;

  result_status := case
    when p_payment_received then 'verified'
    else 'not_received'
  end;
  previous_setting := pg_catalog.current_setting(
    'app.payment_review_authorized',
    true
  );
  perform pg_catalog.set_config('app.payment_review_authorized', 'on', true);

  update public.orders
  set payment_status = result_status,
      payment_verified_by = case when p_payment_received then reviewer_id else null end,
      payment_verified_at = case when p_payment_received then now() else null end
  where id = p_order_id
    and payment_status = 'verification_requested';

  if not found then
    raise exception 'Order does not exist or is not awaiting payment verification';
  end if;

  insert into public.payment_review_events (order_id, reviewed_by, outcome)
  values (
    p_order_id,
    reviewer_id,
    case when p_payment_received then 'received' else 'not_received' end
  );

  perform pg_catalog.set_config(
    'app.payment_review_authorized',
    coalesce(previous_setting, 'off'),
    true
  );

  return result_status;
end;
$$;

revoke all on function public.review_order_payment(bigint, boolean)
  from public, anon, service_role;
grant execute on function public.review_order_payment(bigint, boolean)
  to authenticated;

insert into public.payment_review_events (order_id, reviewed_by, outcome, reviewed_at)
select id, payment_verified_by, 'received', payment_verified_at
from public.orders
where payment_status = 'verified'
  and payment_verified_by is not null
  and payment_verified_at is not null;

alter table public.pricing_rules
  add constraint pricing_rules_active_requires_price
  check (
    not is_active
    or unit_price_npr is not null
    or discount_percent is not null
  );

create function public.get_applicable_pricing_rule(
  p_product_id bigint,
  p_customer_type text,
  p_quantity integer
)
returns setof public.pricing_rules
language plpgsql
stable
set search_path = ''
as $$
begin
  if p_customer_type is null
    or p_customer_type not in ('retail', 'wholesale')
    or p_quantity is null
    or p_quantity <= 0 then
    raise exception 'A valid customer type and positive quantity are required';
  end if;

  return query
  with selected_rule as (
    select rule.*
    from public.pricing_rules as rule
    where rule.product_id = p_product_id
      and rule.customer_type = p_customer_type
      and rule.is_active
      and rule.minimum_quantity <= p_quantity
      and (rule.maximum_quantity is null or rule.maximum_quantity >= p_quantity)
    order by
      rule.minimum_quantity desc,
      rule.maximum_quantity asc nulls last,
      rule.id asc
    limit 1
  )
  select selected_rule.*
  from selected_rule
  where not selected_rule.requires_human_approval;
end;
$$;

comment on function public.get_applicable_pricing_rule(bigint, text, integer) is
  'Selects the matching rule with the greatest minimum quantity; ties use the smallest maximum quantity, then lowest id. Returns no rule when human approval is required.';

revoke all on function public.get_applicable_pricing_rule(bigint, text, integer)
  from public, anon, authenticated;
grant execute on function public.get_applicable_pricing_rule(bigint, text, integer)
  to service_role;

create function public.create_cricket_product_inventory()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
  insert into public.inventory (product_id, stock_quantity, reserved_quantity)
  values (new.id, 0, 0)
  on conflict (product_id) do nothing;
  return new;
end;
$$;

insert into public.inventory (product_id, stock_quantity, reserved_quantity)
select product.id, 0, 0
from public.products as product
on conflict (product_id) do nothing;

create trigger products_create_inventory
after insert on public.products
for each row execute function public.create_cricket_product_inventory();

create function public.guard_cricket_order_item_changes()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if tg_op = 'INSERT' then
    if new.reserved_quantity <> 0 then
      raise exception 'Order items must start without reserved stock';
    end if;
    return new;
  end if;

  if tg_op = 'DELETE' then
    raise exception 'Release reserved stock before deleting an order item';
  end if;

  if new.order_id is distinct from old.order_id then
    raise exception 'An order item cannot be moved to another order';
  end if;

  if new.product_id is distinct from old.product_id
    and old.reserved_quantity > 0 then
    raise exception 'Release reserved stock before changing the product';
  end if;

  if new.reserved_quantity is distinct from old.reserved_quantity
    and pg_catalog.current_setting('app.stock_reservation_authorized', true)
      is distinct from 'on' then
    raise exception 'Reserved stock can only be changed by reservation functions';
  end if;

  return new;
end;
$$;

create trigger order_items_guard_changes
before insert or update on public.order_items
for each row execute function public.guard_cricket_order_item_changes();

create trigger order_items_guard_reserved_delete
before delete on public.order_items
for each row
when (old.reserved_quantity > 0)
execute function public.guard_cricket_order_item_changes();

create or replace function public.reserve_order_item_stock(p_order_item_id bigint)
returns boolean
language plpgsql
set search_path = ''
as $$
declare
  item_product_id bigint;
  item_quantity integer;
  item_reserved_quantity integer;
  quantity_to_reserve integer;
  previous_setting text;
begin
  select product_id, quantity, reserved_quantity
  into item_product_id, item_quantity, item_reserved_quantity
  from public.order_items
  where id = p_order_item_id
  for update;

  if not found then
    return false;
  end if;

  quantity_to_reserve := item_quantity - item_reserved_quantity;
  if quantity_to_reserve = 0 then
    return true;
  end if;

  update public.inventory
  set reserved_quantity = reserved_quantity + quantity_to_reserve
  where product_id = item_product_id
    and stock_quantity - reserved_quantity >= quantity_to_reserve;

  if not found then
    return false;
  end if;

  previous_setting := pg_catalog.current_setting(
    'app.stock_reservation_authorized',
    true
  );
  perform pg_catalog.set_config('app.stock_reservation_authorized', 'on', true);
  update public.order_items
  set reserved_quantity = item_quantity
  where id = p_order_item_id;
  perform pg_catalog.set_config(
    'app.stock_reservation_authorized',
    coalesce(previous_setting, 'off'),
    true
  );

  return true;
end;
$$;

create or replace function public.release_order_item_stock(p_order_item_id bigint)
returns boolean
language plpgsql
set search_path = ''
as $$
declare
  item_product_id bigint;
  item_reserved_quantity integer;
  previous_setting text;
begin
  select product_id, reserved_quantity
  into item_product_id, item_reserved_quantity
  from public.order_items
  where id = p_order_item_id
  for update;

  if not found then
    return false;
  end if;

  if item_reserved_quantity = 0 then
    return true;
  end if;

  update public.inventory
  set reserved_quantity = reserved_quantity - item_reserved_quantity
  where product_id = item_product_id
    and reserved_quantity >= item_reserved_quantity;

  if not found then
    raise exception 'Inventory reservation is inconsistent for order item %', p_order_item_id;
  end if;

  previous_setting := pg_catalog.current_setting(
    'app.stock_reservation_authorized',
    true
  );
  perform pg_catalog.set_config('app.stock_reservation_authorized', 'on', true);
  update public.order_items
  set reserved_quantity = 0
  where id = p_order_item_id;
  perform pg_catalog.set_config(
    'app.stock_reservation_authorized',
    coalesce(previous_setting, 'off'),
    true
  );

  return true;
end;
$$;

revoke all on function public.reserve_order_item_stock(bigint)
  from public, anon, authenticated;
revoke all on function public.release_order_item_stock(bigint)
  from public, anon, authenticated;
grant execute on function public.reserve_order_item_stock(bigint)
  to service_role;
grant execute on function public.release_order_item_stock(bigint)
  to service_role;

create function public.guard_cricket_order_total()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if tg_op = 'INSERT' then
    if new.total_amount_npr <> 0 then
      raise exception 'Order totals are calculated from order items';
    end if;
  elsif new.total_amount_npr is distinct from old.total_amount_npr
    and pg_catalog.current_setting('app.order_total_maintenance', true)
      is distinct from 'on' then
    raise exception 'Order totals are calculated from order items';
  end if;
  return new;
end;
$$;

with computed_totals as (
  select order_row.id,
    coalesce(sum(item.line_total_npr), 0) as total_amount_npr
  from public.orders as order_row
  left join public.order_items as item on item.order_id = order_row.id
  group by order_row.id
)
update public.orders as order_row
set total_amount_npr = computed_totals.total_amount_npr
from computed_totals
where order_row.id = computed_totals.id
  and order_row.total_amount_npr is distinct from computed_totals.total_amount_npr;

create trigger orders_guard_total
before insert or update on public.orders
for each row execute function public.guard_cricket_order_total();

create or replace function public.refresh_cricket_order_total()
returns trigger
language plpgsql
set search_path = ''
as $$
declare
  order_id_to_update bigint;
  total_delta numeric(14, 2);
  previous_setting text;
begin
  if tg_op = 'INSERT' then
    order_id_to_update := new.order_id;
    total_delta := new.line_total_npr;
  elsif tg_op = 'DELETE' then
    order_id_to_update := old.order_id;
    total_delta := -old.line_total_npr;
  else
    order_id_to_update := new.order_id;
    total_delta := new.line_total_npr - old.line_total_npr;
  end if;

  if total_delta = 0 then
    return null;
  end if;

  previous_setting := pg_catalog.current_setting('app.order_total_maintenance', true);
  perform pg_catalog.set_config('app.order_total_maintenance', 'on', true);
  update public.orders
  set total_amount_npr = total_amount_npr + total_delta
  where id = order_id_to_update;
  perform pg_catalog.set_config(
    'app.order_total_maintenance',
    coalesce(previous_setting, 'off'),
    true
  );

  return null;
end;
$$;

revoke all on table public.products, public.inventory, public.customers,
  public.pricing_rules, public.orders, public.order_items
  from public, anon, authenticated;
grant select, insert, update, delete on table
  public.products, public.inventory, public.customers,
  public.pricing_rules, public.orders, public.order_items
  to service_role;

grant usage, select on sequence
  public.products_id_seq,
  public.customers_id_seq,
  public.pricing_rules_id_seq,
  public.orders_id_seq,
  public.order_items_id_seq,
  public.payment_review_events_id_seq
  to service_role;
