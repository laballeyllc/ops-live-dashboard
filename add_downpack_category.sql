-- t140: the stock pull now saves each product's Downpack Product and Category (from the same Finale report the
-- build script reads), so the Production List can mark the SKUs the script will never draft.
-- Run this once in the Supabase SQL Editor BEFORE the new code is pushed. Safe to run again.

alter table stock_levels add column if not exists downpack text;
alter table stock_levels add column if not exists category text;

select column_name, data_type
  from information_schema.columns
 where table_name = 'stock_levels' and column_name in ('downpack', 'category')
 order by column_name;
