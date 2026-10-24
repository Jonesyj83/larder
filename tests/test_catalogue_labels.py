import sqlite3
import unittest

from app import db as database, pricing


def item(key, name, base_type=None, food=1, **fields):
    return dict(store_item_id=str(key), name=name, brand='', size='', price=3,
                ai_base_type=base_type, ai_food_for_humans=food, **fields)


class CatalogueLabels(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript(database.SCHEMA)
        self.addCleanup(self.db.close)

    def pick(self, query, pool, **kwargs):
        # Selection must not depend on retailer retrieval order.
        selected = [pricing.strongest_match(query, order, **kwargs)
                    for order in (pool, list(reversed(pool)))]
        self.assertEqual(selected[0], selected[1])
        return selected[0]

    def test_sausages_are_not_rolls_or_mince_but_explicit_requests_win(self):
        pool = [item(1, 'Beef Sausages', 'raw beef sausages'),
                item(2, 'Sausage Roll', 'sausage roll'),
                item(3, 'Sausage Mince', 'sausage mince')]
        self.assertEqual(self.pick('sausage', pool)['store_item_id'], '1')
        self.assertEqual(self.pick('sausage roll', pool)['store_item_id'], '2')
        self.assertEqual(self.pick('sausage mince', pool)['store_item_id'], '3')
        self.assertIsNotNone(self.pick('sausage', pool[1:]))

    def test_raw_breast_beats_cooked_and_compound_products(self):
        pool = [item(1, 'Fresh Chicken Breast', 'raw chicken breast'),
                item(2, 'Chicken Breast', 'cooked chicken breast'),
                item(3, 'Chicken Breast Schnitzel', 'chicken breast schnitzel'),
                item(4, 'Chicken Breast Tenders', 'crumbed chicken tenders'),
                item(5, 'Chicken Breast Nuggets', 'chicken nuggets')]
        self.assertEqual(self.pick('chicken breast', pool)['store_item_id'], '1')
        for key, detail in [(3, 'schnitzel'), (4, 'tenders'), (5, 'nuggets')]:
            with self.subTest(detail=detail):
                self.assertEqual(self.pick('chicken breast ' + detail, pool)['store_item_id'], str(key))
        pool[1]['name'] = 'Cooked Chicken Breast'
        self.assertEqual(self.pick('chicken breast', pool, preferred_type={'cooked'})['store_item_id'], '2')

    def test_unrelated_label_cannot_beat_an_available_raw_type(self):
        pool = [item(1, 'Fresh Whole Chicken', 'raw whole chicken'),
                item(2, 'Chicken Cup Noodles', 'instant cup noodles'),
                item(3, 'Shredded Chicken', 'shredded cooked chicken'),
                item(4, 'Butter Chicken', 'ready meal butter chicken')]
        self.assertEqual(self.pick('chicken', pool)['store_item_id'], '1')

    def test_prepared_labels_do_not_define_a_default_preparation(self):
        pool = [item(1, 'Salmon Portions', 'atlantic salmon portions'),
                item(2, 'Smoked Salmon', 'smoked salmon')]
        before = pricing.strongest_match('salmon', [dict(c, ai_base_type=None) for c in pool])
        self.assertEqual(self.pick('salmon', pool)['store_item_id'], before['store_item_id'])

    def test_raw_as_a_variant_does_not_override_plain_choices(self):
        for query, plain, variant, base in [
                ('sugar', 'White Sugar', 'Raw Sugar', 'raw sugar'),
                ('butter', 'Salted Butter', 'Unsalted Butter', 'raw unsalted butter')]:
            with self.subTest(query=query):
                pool = [item(1, plain, plain.lower()), item(2, variant, base)]
                before = pricing.strongest_match(query, [dict(c, ai_base_type=None) for c in pool])
                self.assertEqual(self.pick(query, pool)['store_item_id'], before['store_item_id'])

    def test_labels_cannot_supply_missing_query_words_or_override_brand_size(self):
        plain = item(1, 'Chicken Breast', 'raw chicken breast')
        self.assertIsNone(pricing.strongest_match('raw chicken breast', [plain]))
        branded = item(2, 'Sausage Rolls', 'sausage roll')
        branded['brand'] = 'Patties'
        pool = [item(1, 'Beef Sausages', 'raw beef sausages'), branded]
        self.assertEqual(self.pick('patties sausage', pool)['store_item_id'], '2')
        pool[0]['size'], pool[1]['size'] = '500g', '1kg'
        self.assertEqual(self.pick('1kg sausage', pool)['store_item_id'], '2')
        pool[0]['size'] = '900g'
        self.assertEqual(self.pick('1kg sausage', pool)['store_item_id'], '2')

    def test_remembered_type_and_retailer_class_still_outrank_labels(self):
        pool = [item(1, 'Beef Sausages', 'raw beef sausages'),
                item(2, 'Sausage Rolls', 'sausage roll')]
        self.assertEqual(self.pick('sausage', pool, preferred_type={'roll'})['store_item_id'], '2')
        pool[0]['classification'] = {'primary': [['Butchery']]}
        pool[1]['classification'] = {'primary': [['Sausage Bakery']]}
        self.assertEqual(self.pick('sausage', pool, preferred_classification={frozenset({'sausage', 'bakery'})})['store_item_id'], '2')

    def test_positive_food_evidence_disambiguates_without_blocking_household_or_pets(self):
        pool = [item(1, 'Premium Chicken Breast', 'raw chicken breast'),
                item(2, 'Chicken Breast', None, food=0)]
        self.assertEqual(self.pick('chicken breast', pool)['store_item_id'], '1')
        self.assertEqual(self.pick('chicken breast', [pool[1]])['store_item_id'], '2')
        for query, base in [('dog food', 'dog food'), ('toilet paper', 'toilet paper')]:
            with self.subTest(query=query):
                good = item(1, query, base, food=0)
                other = item(2, query + ' Holder', base + ' holder', food=0)
                self.assertEqual(self.pick(query, [good, other])['store_item_id'], '1')
        pet = item(1, 'Chicken Dog Food', 'dog food', food=0)
        edible = item(2, 'Chicken Dog Food Bites', 'chicken dog food', food=1)
        self.assertEqual(self.pick('chicken dog food', [pet, edible])['store_item_id'], '1')

    def test_absent_coarse_and_parenthetical_labels_preserve_choices(self):
        for label in (None, '', '   ', 42, 'dip'):
            with self.subTest(label=label):
                pool = [item(1, 'French Onion Dip', label),
                        item(2, 'French Onion Dip Tub', 'french onion dip')]
                self.assertEqual(self.pick('french onion dip', pool)['store_item_id'], '1')
        pool = [item(1, 'Carrots', 'carrots (loose)'),
                item(2, 'Snacking Carrots', 'raw carrot')]
        self.assertEqual(self.pick('carrot', pool)['store_item_id'], '1')
        pool = [item(1, 'Sausage Roll'), item(2, 'Beef Sausages')]
        before = self.pick('sausage', pool)
        for c in pool:
            c.pop('ai_base_type')
            c.pop('ai_food_for_humans')
        self.assertEqual(before['store_item_id'], self.pick('sausage', pool)['store_item_id'])

    def test_all_store_retrieval_paths_carry_optional_labels_without_schema_writes(self):
        self.db.execute("INSERT INTO iga_catalogue_store(id,store_id,location) VALUES(1,'local','piara waters')")
        for store, (table, key) in pricing._CATALOGUE_TABLES.items():
            with self.subTest(store=store):
                self.db.execute(f"INSERT INTO {table}({key},name) VALUES(1,'Carrots')")
                legacy = pricing.search(store, 'carrot', 'Piara Waters', conn=self.db)
                self.assertIsNone(legacy[0]['ai_base_type'])
                self.assertIsNone(legacy[0]['ai_food_for_humans'])
                for field, kind in [('ai_base_type', 'TEXT'), ('ai_food_for_humans', 'INTEGER')]:
                    self.db.execute(f'ALTER TABLE {table} ADD COLUMN {field} {kind}')
                self.db.execute(f"UPDATE {table} SET ai_base_type='raw carrot', ai_food_for_humans=1")
                schema = self.db.execute('SELECT sql FROM sqlite_master ORDER BY name').fetchall()
                changes = self.db.total_changes
                for query in ('carrot', 'carrott'):
                    found = pricing.search(store, query, 'Piara Waters', conn=self.db)
                    self.assertEqual(found[0]['ai_base_type'], 'raw carrot')
                    self.assertEqual(found[0]['ai_food_for_humans'], 1)
                self.assertEqual(changes, self.db.total_changes)
                self.assertEqual(schema, self.db.execute('SELECT sql FROM sqlite_master ORDER BY name').fetchall())
