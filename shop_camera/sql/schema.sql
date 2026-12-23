-- Schema CSDL PostgreSQL thuần cho hệ thống Shop_Camera
-- Không sử dụng ORM; toàn bộ truy vấn sử dụng SQL tham số hóa qua psycopg

CREATE TABLE IF NOT EXISTS customers (
    id SERIAL PRIMARY KEY,
    full_name VARCHAR(100) NOT NULL,
    phone VARCHAR(15) UNIQUE NOT NULL,
    email VARCHAR(120) UNIQUE NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS customer_addresses (
    id SERIAL PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    recipient_name VARCHAR(100) NOT NULL,
    phone VARCHAR(15) NOT NULL,
    province_name VARCHAR(100) NOT NULL,
    ward_name VARCHAR(100) NOT NULL,
    street_address VARCHAR(200) NOT NULL,
    is_default BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_customer_addresses_owner
    ON customer_addresses (customer_id, is_default DESC, id ASC);

CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    username VARCHAR(50) UNIQUE NOT NULL,
    email VARCHAR(120) UNIQUE NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    full_name VARCHAR(100) NOT NULL,
    role VARCHAR(20) NOT NULL DEFAULT 'admin' CHECK (role IN ('admin', 'staff')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS brands (
    id SERIAL PRIMARY KEY,
    name VARCHAR(80) UNIQUE NOT NULL,
    slug VARCHAR(80) UNIQUE NOT NULL,
    country VARCHAR(60) DEFAULT '',
    description TEXT DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS categories (
    id SERIAL PRIMARY KEY,
    name VARCHAR(80) UNIQUE NOT NULL,
    slug VARCHAR(80) UNIQUE NOT NULL,
    description TEXT DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS products (
    id SERIAL PRIMARY KEY,
    sku VARCHAR(50) UNIQUE NOT NULL,
    name VARCHAR(200) NOT NULL,
    slug VARCHAR(220) UNIQUE NOT NULL,
    brand_id INTEGER NOT NULL REFERENCES brands(id) ON DELETE RESTRICT,
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE RESTRICT,
    product_type VARCHAR(20) NOT NULL,
    condition VARCHAR(10) NOT NULL CHECK (condition IN ('new', 'used')),
    condition_percent INTEGER NOT NULL DEFAULT 100 CHECK (condition_percent BETWEEN 50 AND 100),
    mount_type VARCHAR(40) NOT NULL DEFAULT 'Universal',
    price INTEGER NOT NULL CHECK (price >= 0),
    original_price INTEGER CHECK (original_price IS NULL OR original_price >= price),
    stock INTEGER NOT NULL DEFAULT 0 CHECK (stock >= 0),
    warranty_months INTEGER NOT NULL DEFAULT 12 CHECK (warranty_months >= 0),
    is_contact_only BOOLEAN NOT NULL DEFAULT FALSE,
    origin_type VARCHAR(24) NOT NULL DEFAULT 'official_new',
    test_days INTEGER NOT NULL DEFAULT 15 CHECK (test_days >= 0),
    highlights_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    gifts_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    specs JSONB NOT NULL DEFAULT '{}'::jsonb,
    description TEXT DEFAULT '',
    video_url TEXT NOT NULL DEFAULT '',
    image_filename VARCHAR(500) DEFAULT '',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Nâng cấp idempotent cho CSDL v1 đang chạy sẵn (an toàn khi chạy nhiều lần)
ALTER TABLE products ADD COLUMN IF NOT EXISTS is_contact_only BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE products ADD COLUMN IF NOT EXISTS origin_type VARCHAR(24) NOT NULL DEFAULT 'official_new';
ALTER TABLE products ADD COLUMN IF NOT EXISTS test_days INTEGER NOT NULL DEFAULT 15;
ALTER TABLE products ADD COLUMN IF NOT EXISTS highlights_json JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE products ADD COLUMN IF NOT EXISTS gifts_json JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE products ADD COLUMN IF NOT EXISTS video_url TEXT NOT NULL DEFAULT '';
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name='products'
          AND column_name='image_filename' AND character_maximum_length < 500) THEN
        ALTER TABLE products ALTER COLUMN image_filename TYPE VARCHAR(500);
    END IF;
END $$;
ALTER TABLE products DROP CONSTRAINT IF EXISTS products_price_check;
ALTER TABLE products ADD CONSTRAINT products_price_check CHECK (price >= 0);
ALTER TABLE products DROP CONSTRAINT IF EXISTS products_product_type_check;
ALTER TABLE products ADD CONSTRAINT products_product_type_check
    CHECK (product_type IN ('body', 'lens', 'combo', 'accessory', 'drone', 'action_cam', 'gimbal', 'skin'));
ALTER TABLE products DROP CONSTRAINT IF EXISTS products_origin_type_check;
ALTER TABLE products ADD CONSTRAINT products_origin_type_check
    CHECK (origin_type IN ('official_new', 'imported_new', 'used'));

CREATE INDEX IF NOT EXISTS idx_products_filter
    ON products (product_type, condition, mount_type, brand_id, category_id, is_active);

CREATE TABLE IF NOT EXISTS product_variants (
    id SERIAL PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    sku VARCHAR(60) UNIQUE NOT NULL,
    variant_label VARCHAR(160) NOT NULL,
    mount_code VARCHAR(40) NOT NULL DEFAULT '',
    price INTEGER NOT NULL CHECK (price >= 0),
    original_price INTEGER CHECK (original_price IS NULL OR original_price >= price),
    stock INTEGER NOT NULL DEFAULT 0 CHECK (stock >= 0),
    is_default BOOLEAN NOT NULL DEFAULT FALSE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_product_variants_product
    ON product_variants (product_id, is_active);
CREATE INDEX IF NOT EXISTS idx_product_variants_mount
    ON product_variants (mount_code);

ALTER TABLE product_variants ALTER COLUMN variant_label TYPE VARCHAR(160);

CREATE TABLE IF NOT EXISTS product_images (
    id SERIAL PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    filename VARCHAR(500) NOT NULL,
    is_primary BOOLEAN NOT NULL DEFAULT FALSE,
    sort_order INTEGER NOT NULL DEFAULT 0
);

ALTER TABLE product_images ALTER COLUMN filename TYPE VARCHAR(500);

CREATE TABLE IF NOT EXISTS product_units (
    id SERIAL PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    serial_number VARCHAR(80) UNIQUE NOT NULL,
    shutter_count INTEGER CHECK (shutter_count IS NULL OR shutter_count >= 0),
    cosmetic_note TEXT DEFAULT '',
    status VARCHAR(20) NOT NULL DEFAULT 'available'
        CHECK (status IN ('available', 'reserved', 'sold')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_product_units_avail
    ON product_units (product_id, status);

CREATE TABLE IF NOT EXISTS orders (
    id SERIAL PRIMARY KEY,
    order_code VARCHAR(32) UNIQUE NOT NULL,
    customer_name VARCHAR(100) NOT NULL,
    phone VARCHAR(15) NOT NULL,
    email VARCHAR(120) DEFAULT '',
    delivery_method VARCHAR(20) NOT NULL DEFAULT 'ship' CHECK (delivery_method IN ('ship', 'pickup')),
    shipping_address VARCHAR(255) NOT NULL,
    payment_method VARCHAR(30) NOT NULL DEFAULT 'cod' CHECK (payment_method IN ('cod', 'bank_transfer', 'deposit_store')),
    subtotal INTEGER NOT NULL CHECK (subtotal >= 0),
    shipping_fee INTEGER NOT NULL DEFAULT 0 CHECK (shipping_fee >= 0),
    deposit_amount INTEGER NOT NULL DEFAULT 0 CHECK (deposit_amount >= 0),
    total_amount INTEGER NOT NULL CHECK (total_amount >= 0),
    note TEXT DEFAULT '',
    status VARCHAR(30) NOT NULL DEFAULT 'Chờ xác nhận'
        CHECK (status IN ('Chờ xác nhận', 'Đã giữ máy', 'Đang giao', 'Hoàn tất', 'Đã huỷ')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE orders ADD COLUMN IF NOT EXISTS shipping_province VARCHAR(100) NOT NULL DEFAULT '';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS shipping_ward VARCHAR(100) NOT NULL DEFAULT '';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS shipping_street VARCHAR(200) NOT NULL DEFAULT '';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_status VARCHAR(20) NOT NULL DEFAULT 'unpaid';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_environment VARCHAR(20) NOT NULL DEFAULT '';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_ref VARCHAR(120) NOT NULL DEFAULT '';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS paid_amount INTEGER NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ;
ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_payment_status_check;
ALTER TABLE orders ADD CONSTRAINT orders_payment_status_check
    CHECK (payment_status IN ('unpaid', 'partial', 'paid'));
CREATE INDEX IF NOT EXISTS idx_orders_customer ON orders (customer_id, created_at DESC);

CREATE TABLE IF NOT EXISTS order_items (
    id SERIAL PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
    variant_id INTEGER REFERENCES product_variants(id) ON DELETE SET NULL,
    unit_id INTEGER REFERENCES product_units(id) ON DELETE SET NULL,
    product_name_snapshot VARCHAR(200) NOT NULL,
    variant_label_snapshot VARCHAR(120) NOT NULL DEFAULT '',
    gifts_snapshot JSONB NOT NULL DEFAULT '[]'::jsonb,
    serial_snapshot VARCHAR(80) DEFAULT '',
    unit_price INTEGER NOT NULL CHECK (unit_price >= 0),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    warranty_months INTEGER NOT NULL DEFAULT 12
);

ALTER TABLE order_items ADD COLUMN IF NOT EXISTS variant_id INTEGER REFERENCES product_variants(id) ON DELETE SET NULL;
ALTER TABLE order_items ADD COLUMN IF NOT EXISTS variant_label_snapshot VARCHAR(120) NOT NULL DEFAULT '';
ALTER TABLE order_items ADD COLUMN IF NOT EXISTS gifts_snapshot JSONB NOT NULL DEFAULT '[]'::jsonb;

CREATE TABLE IF NOT EXISTS order_status_history (
    id SERIAL PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    status VARCHAR(30) NOT NULL,
    note TEXT DEFAULT '',
    changed_by VARCHAR(60) DEFAULT 'system',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS warranties (
    id SERIAL PRIMARY KEY,
    warranty_code VARCHAR(40) UNIQUE NOT NULL,
    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    order_item_id INTEGER NOT NULL REFERENCES order_items(id) ON DELETE CASCADE,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
    serial_number VARCHAR(80) NOT NULL,
    customer_name VARCHAR(100) NOT NULL,
    customer_phone VARCHAR(15) NOT NULL,
    start_date DATE NOT NULL,
    end_date DATE NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'expired', 'void')),
    note TEXT DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_warranties_lookup
    ON warranties (serial_number, customer_phone);

CREATE TABLE IF NOT EXISTS product_reviews (
    id SERIAL PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    order_id INTEGER REFERENCES orders(id) ON DELETE SET NULL,
    customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL,
    reviewer_name VARCHAR(100) NOT NULL,
    rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
    comment TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE product_reviews ADD COLUMN IF NOT EXISTS order_id INTEGER REFERENCES orders(id) ON DELETE SET NULL;
ALTER TABLE product_reviews ADD COLUMN IF NOT EXISTS customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_product_reviews_product
    ON product_reviews (product_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_product_reviews_order_product
    ON product_reviews (order_id, product_id);

CREATE TABLE IF NOT EXISTS warranty_service_tickets (
    id SERIAL PRIMARY KEY,
    ticket_code VARCHAR(40) UNIQUE NOT NULL,
    serial_number VARCHAR(80) DEFAULT '',
    customer_name VARCHAR(100) NOT NULL,
    customer_phone VARCHAR(15) NOT NULL,
    device_name VARCHAR(200) NOT NULL,
    service_type VARCHAR(40) NOT NULL DEFAULT 'cleaning_calibration'
        CHECK (service_type IN ('warranty_swap', 'manufacturer_warranty', 'cleaning_calibration', 'paid_repair')),
    shutter_count INTEGER CHECK (shutter_count IS NULL OR shutter_count >= 0),
    received_accessories VARCHAR(255) DEFAULT '',
    issue_description TEXT NOT NULL,
    estimated_cost INTEGER NOT NULL DEFAULT 0 CHECK (estimated_cost >= 0),
    status VARCHAR(30) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'inspecting', 'repairing', 'ready_for_pickup', 'completed', 'rejected')),
    admin_note TEXT DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE orders ADD COLUMN IF NOT EXISTS shipping_province VARCHAR(100) NOT NULL DEFAULT '';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS shipping_ward VARCHAR(100) NOT NULL DEFAULT '';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS shipping_street VARCHAR(200) NOT NULL DEFAULT '';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_status VARCHAR(20) NOT NULL DEFAULT 'unpaid';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_environment VARCHAR(20) NOT NULL DEFAULT '';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_ref VARCHAR(120) NOT NULL DEFAULT '';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS paid_amount INTEGER NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ;
ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_payment_status_check;
ALTER TABLE orders ADD CONSTRAINT orders_payment_status_check
    CHECK (payment_status IN ('unpaid', 'partial', 'paid'));
CREATE INDEX IF NOT EXISTS idx_orders_customer ON orders (customer_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_service_tickets_lookup
    ON warranty_service_tickets (serial_number, customer_phone, status);

-- Existing orders have no deadline. Never expire reservations retroactively.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS hold_until TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS idx_order_expiry ON orders(hold_until)
    WHERE status = 'Chờ xác nhận' AND payment_status = 'unpaid' AND hold_until IS NOT NULL;

CREATE TABLE IF NOT EXISTS payments (
    id BIGSERIAL PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders(id),
    source VARCHAR(20) NOT NULL,
    reference VARCHAR(120) NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (source, reference),
    UNIQUE (order_id, reference)
);
CREATE INDEX IF NOT EXISTS idx_payments_order ON payments(order_id);

-- Each variant is capped by shared stock. Used devices also require an available unit.
CREATE OR REPLACE VIEW products_available AS
SELECT p.*, LEAST(
    p.stock,
    COALESCE((SELECT SUM(v.stock) FROM product_variants v
              WHERE v.product_id=p.id AND v.is_active), p.stock),
    CASE WHEN p.condition='used' THEN
        (SELECT COUNT(*) FROM product_units u WHERE u.product_id=p.id AND u.status='available')
        ELSE p.stock END
)::integer AS sellable_stock
FROM products p;
