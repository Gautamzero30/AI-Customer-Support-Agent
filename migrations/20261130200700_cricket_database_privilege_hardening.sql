create or replace function public.guard_cricket_payment_review()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
  reviewer_id uuid;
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

  if new.payment_status = 'verification_requested'
    and old.payment_status in ('unverified', 'verification_requested', 'not_received')
    and new.payment_verified_by is null
    and new.payment_verified_at is null then
    return new;
  end if;

  reviewer_id := auth.uid();
  if old.payment_status = 'verification_requested'
    and new.payment_status in ('verified', 'not_received')
    and reviewer_id is not null
    and exists (
      select 1
      from public.staff_permissions
      where user_id = reviewer_id
        and permission = 'verify_payments'
    )
    and (
      (
        new.payment_status = 'verified'
        and new.payment_verified_by = reviewer_id
        and new.payment_verified_at is not null
      )
      or (
        new.payment_status = 'not_received'
        and new.payment_verified_by is null
        and new.payment_verified_at is null
      )
    ) then
    return new;
  end if;

  raise exception 'Payment results can only be recorded by authorized staff';
end;
$$;

create or replace function public.review_order_payment(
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

  return result_status;
end;
$$;

create or replace function public.get_applicable_pricing_rule(
  p_product_id bigint,
  p_customer_type text,
  p_quantity integer
)
returns setof public.pricing_rules
language plpgsql
stable
security definer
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

create or replace function public.guard_cricket_order_item_changes()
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

  return new;
end;
$$;

create or replace function public.reserve_order_item_stock(p_order_item_id bigint)
returns boolean
language plpgsql
security definer
set search_path = ''
as $$
declare
  item_product_id bigint;
  item_quantity integer;
  item_reserved_quantity integer;
  quantity_to_reserve integer;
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

  update public.order_items
  set reserved_quantity = item_quantity
  where id = p_order_item_id;

  return true;
end;
$$;

create or replace function public.release_order_item_stock(p_order_item_id bigint)
returns boolean
language plpgsql
security definer
set search_path = ''
as $$
declare
  item_product_id bigint;
  item_reserved_quantity integer;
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

  update public.order_items
  set reserved_quantity = 0
  where id = p_order_item_id;

  return true;
end;
$$;

create or replace function public.guard_cricket_order_total()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if tg_op = 'INSERT' and new.total_amount_npr <> 0 then
    raise exception 'Order totals are calculated from order items';
  end if;
  return new;
end;
$$;

create or replace function public.refresh_cricket_order_total()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
  order_id_to_update bigint;
  total_delta numeric(14, 2);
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

  update public.orders
  set total_amount_npr = total_amount_npr + total_delta
  where id = order_id_to_update;

  return null;
end;
$$;

revoke update on table public.orders from service_role;
grant update (customer_id, status, payment_status)
  on table public.orders to service_role;

revoke update on table public.order_items from service_role;
grant update (product_id, quantity, unit_price_npr)
  on table public.order_items to service_role;

revoke update on table public.inventory from service_role;
grant update (stock_quantity) on table public.inventory to service_role;

revoke all on function public.reserve_order_item_stock(bigint)
  from public, anon, authenticated;
revoke all on function public.release_order_item_stock(bigint)
  from public, anon, authenticated;
grant execute on function public.reserve_order_item_stock(bigint)
  to service_role;
grant execute on function public.release_order_item_stock(bigint)
  to service_role;

revoke all on function public.review_order_payment(bigint, boolean)
  from public, anon, service_role;
grant execute on function public.review_order_payment(bigint, boolean)
  to authenticated;

revoke all on function public.get_applicable_pricing_rule(bigint, text, integer)
  from public, anon, authenticated;
grant execute on function public.get_applicable_pricing_rule(bigint, text, integer)
  to service_role;

do $$
begin
  if not exists (
    select 1 from pg_catalog.pg_roles
    where rolname = 'cricket_customer_support_backend'
  ) then
    create role cricket_customer_support_backend
      nologin nosuperuser nobypassrls;
  elsif exists (
    select 1 from pg_catalog.pg_roles
    where rolname = 'cricket_customer_support_backend'
      and (rolsuper or rolcanlogin or rolbypassrls)
  ) then
    raise exception 'cricket_customer_support_backend exists with unsafe role attributes';
  end if;

  execute pg_catalog.format(
    'grant connect on database %I to cricket_customer_support_backend',
    pg_catalog.current_database()
  );
end;
$$;

grant usage on schema public to cricket_customer_support_backend;

create policy cricket_backend_events
  on public.events for all to cricket_customer_support_backend
  using (true) with check (true);
create policy cricket_backend_tickets
  on public.tickets for all to cricket_customer_support_backend
  using (true) with check (true);
create policy cricket_backend_messages
  on public.messages for all to cricket_customer_support_backend
  using (true) with check (true);
create policy cricket_backend_knowledge_base
  on public.knowledge_base for all to cricket_customer_support_backend
  using (true) with check (true);

create policy cricket_backend_products
  on public.products for all to cricket_customer_support_backend
  using (true) with check (true);
create policy cricket_backend_inventory
  on public.inventory for all to cricket_customer_support_backend
  using (true) with check (true);
create policy cricket_backend_customers
  on public.customers for all to cricket_customer_support_backend
  using (true) with check (true);
create policy cricket_backend_orders
  on public.orders for all to cricket_customer_support_backend
  using (true) with check (true);
create policy cricket_backend_order_items
  on public.order_items for all to cricket_customer_support_backend
  using (true) with check (true);

grant select, insert, update on table
  public.events, public.tickets, public.knowledge_base,
  public.products, public.customers
  to cricket_customer_support_backend;
grant insert on table public.messages to cricket_customer_support_backend;
grant select, update (stock_quantity) on table public.inventory
  to cricket_customer_support_backend;
grant select, insert on table public.orders, public.order_items
  to cricket_customer_support_backend;
grant update (customer_id, status, payment_status)
  on table public.orders to cricket_customer_support_backend;
grant update (product_id, quantity, unit_price_npr)
  on table public.order_items to cricket_customer_support_backend;

revoke all on table public.pricing_rules
  from service_role, cricket_customer_support_backend;
grant execute on function public.get_applicable_pricing_rule(bigint, text, integer)
  to cricket_customer_support_backend;

grant usage, select on sequence
  public.events_id_seq,
  public.tickets_id_seq,
  public.messages_id_seq,
  public.knowledge_base_id_seq
  to cricket_customer_support_backend;
grant usage, select on sequence
  public.products_id_seq,
  public.customers_id_seq,
  public.orders_id_seq,
  public.order_items_id_seq
  to cricket_customer_support_backend;

grant execute on function public.reserve_order_item_stock(bigint)
  to cricket_customer_support_backend;
grant execute on function public.release_order_item_stock(bigint)
  to cricket_customer_support_backend;
