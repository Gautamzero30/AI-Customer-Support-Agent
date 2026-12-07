create table products (
  id bigint generated always as identity primary key,
  sku text not null unique check (btrim(sku) <> ''),
  name text not null check (btrim(name) <> ''),
  category text not null check (category in (
    'cricket-bats',
    'cricket-balls',
    'batting-equipment',
    'wicketkeeping-equipment',
    'cricket-clothing-jerseys',
    'cricket-footwear',
    'cricket-accessories',
    'cricket-training-equipment',
    'ground-match-equipment',
    'cricket-kits-wholesale-packages'
  )),
  brand text,
  model text,
  description text,
  specifications jsonb not null default '{}'::jsonb
    check (jsonb_typeof(specifications) = 'object'),
  size text,
  material text,
  retail_price_npr numeric(12, 2) check (retail_price_npr >= 0),
  wholesale_price_npr numeric(12, 2) check (wholesale_price_npr >= 0),
  warranty_information text,
  is_active boolean not null default true,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table inventory (
  product_id bigint primary key references products (id) on delete restrict,
  stock_quantity integer not null default 0 check (stock_quantity >= 0),
  reserved_quantity integer not null default 0
    check (reserved_quantity >= 0 and reserved_quantity <= stock_quantity),
  available_quantity integer generated always as
    (stock_quantity - reserved_quantity) stored,
  updated_at timestamptz not null default now()
);

create table customers (
  id bigint generated always as identity primary key,
  customer_type text not null check (customer_type in ('retail', 'wholesale')),
  customer_kind text not null check (customer_kind in (
    'individual',
    'shop',
    'club',
    'academy',
    'school',
    'college',
    'team',
    'reseller',
    'other'
  )),
  name text not null check (btrim(name) <> ''),
  organization_name text,
  email text check (email is null or btrim(email) <> ''),
  phone text check (phone is null or btrim(phone) <> ''),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create index customers_email_idx on customers (lower(email)) where email is not null;

create table pricing_rules (
  id bigint generated always as identity primary key,
  product_id bigint not null references products (id) on delete cascade,
  customer_type text not null check (customer_type in ('retail', 'wholesale')),
  minimum_quantity integer not null default 1 check (minimum_quantity > 0),
  maximum_quantity integer check (
    maximum_quantity is null or maximum_quantity >= minimum_quantity
  ),
  unit_price_npr numeric(12, 2) check (unit_price_npr >= 0),
  discount_percent numeric(5, 2) check (
    discount_percent is null or discount_percent between 0 and 100
  ),
  requires_human_approval boolean not null default false,
  is_active boolean not null default true,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (product_id, customer_type, minimum_quantity),
  check (unit_price_npr is null or discount_percent is null)
);

create index pricing_rules_product_active_idx
  on pricing_rules (product_id, customer_type, minimum_quantity)
  where is_active;

create table orders (
  id bigint generated always as identity primary key,
  customer_id bigint not null references customers (id) on delete restrict,
  status text not null default 'pending' check (status in (
    'pending',
    'awaiting_payment_verification',
    'confirmed',
    'processing',
    'shipped',
    'delivered',
    'cancelled'
  )),
  payment_status text not null default 'unverified' check (payment_status in (
    'unverified',
    'verification_requested',
    'verified',
    'not_received'
  )),
  payment_verified_by uuid references auth.users (id) on delete restrict,
  payment_verified_at timestamptz,
  total_amount_npr numeric(14, 2) not null default 0
    check (total_amount_npr >= 0),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  check ((payment_verified_by is null) = (payment_verified_at is null)),
  check (
    (payment_status = 'verified') =
    (payment_verified_by is not null and payment_verified_at is not null)
  )
);

create index orders_customer_created_idx on orders (customer_id, created_at desc);
create index orders_status_created_idx on orders (status, created_at desc);

create table order_items (
  id bigint generated always as identity primary key,
  order_id bigint not null references orders (id) on delete restrict,
  product_id bigint not null references products (id) on delete restrict,
  quantity integer not null check (quantity > 0),
  reserved_quantity integer not null default 0
    check (reserved_quantity >= 0 and reserved_quantity <= quantity),
  unit_price_npr numeric(12, 2) not null check (unit_price_npr >= 0),
  line_total_npr numeric(14, 2) generated always as
    (quantity * unit_price_npr) stored,
  created_at timestamptz not null default now(),
  unique (order_id, product_id)
);

create index order_items_product_id_idx on order_items (product_id);

create function set_cricket_updated_at()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

create trigger products_updated_at
before update on products
for each row execute function set_cricket_updated_at();

create trigger inventory_updated_at
before update on inventory
for each row execute function set_cricket_updated_at();

create trigger customers_updated_at
before update on customers
for each row execute function set_cricket_updated_at();

create trigger pricing_rules_updated_at
before update on pricing_rules
for each row execute function set_cricket_updated_at();

create trigger orders_updated_at
before update on orders
for each row execute function set_cricket_updated_at();

create function refresh_cricket_order_total()
returns trigger
language plpgsql
set search_path = ''
as $$
declare
  affected_order_id bigint;
begin
  if tg_op = 'UPDATE' and old.order_id <> new.order_id then
    update public.orders
    set total_amount_npr = coalesce(
      (select sum(line_total_npr) from public.order_items where order_id = old.order_id),
      0
    )
    where id = old.order_id;
  end if;

  if tg_op = 'DELETE' then
    affected_order_id := old.order_id;
  else
    affected_order_id := new.order_id;
  end if;

  update public.orders
  set total_amount_npr = coalesce(
    (select sum(line_total_npr) from public.order_items where order_id = affected_order_id),
    0
  )
  where id = affected_order_id;

  return null;
end;
$$;

create trigger order_items_refresh_total
after insert or update or delete on order_items
for each row execute function refresh_cricket_order_total();

create function reserve_order_item_stock(p_order_item_id bigint)
returns boolean
language plpgsql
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

create function release_order_item_stock(p_order_item_id bigint)
returns boolean
language plpgsql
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

revoke all on function reserve_order_item_stock(bigint) from public, anon, authenticated;
revoke all on function release_order_item_stock(bigint) from public, anon, authenticated;
grant execute on function reserve_order_item_stock(bigint) to service_role;
grant execute on function release_order_item_stock(bigint) to service_role;

alter table products enable row level security;
alter table inventory enable row level security;
alter table customers enable row level security;
alter table pricing_rules enable row level security;
alter table orders enable row level security;
alter table order_items enable row level security;
