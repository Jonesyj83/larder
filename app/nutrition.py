"""Local nutrient profiles and conservative recipe estimates."""
import json
import math

from .stock import conversion_factor

FIELDS = ('calories_kcal', 'protein_g', 'carbohydrate_g', 'sugars_g', 'fat_g',
          'saturated_fat_g', 'fibre_g', 'sodium_mg')
USDA_NUTRIENTS = {'1008': 'calories_kcal', '2047': 'calories_kcal', '2048': 'calories_kcal', '1003': 'protein_g', '1005': 'carbohydrate_g',
                  '2000': 'sugars_g', '1004': 'fat_g', '1258': 'saturated_fat_g',
                  '1079': 'fibre_g', '1093': 'sodium_mg'}


def calculate(db, ingredients, servings):
    totals = dict.fromkeys(FIELDS, 0.0)
    missing, sources = [], set()
    for ingredient in ingredients:
        if ingredient.get('nutrition_amount_unknown'):
            missing.append(ingredient['name'] + ': consumed amount is unknown')
            totals = dict.fromkeys(FIELDS)
            continue
        profile = db.execute('SELECT * FROM product_nutrition WHERE product_id=?',
                             (ingredient['product_id'],)).fetchone()
        if not profile:
            missing.append(ingredient['name'] + ': choose a nutrient profile or enter its label')
            totals = dict.fromkeys(FIELDS)
            continue
        sources.add(profile['source'])
        values = json.loads(profile['nutrients'])
        unit = db.execute('SELECT id FROM units WHERE name=?', (profile['basis_unit'],)).fetchone()
        amount = ingredient.get('nutrition_amount')
        if amount is None:
            amount = ingredient['amount']
            source_unit = ingredient['unit_id'] or ingredient['stock_unit_id']
        else:
            source_unit = ingredient.get('nutrition_unit_id') or ingredient['unit_id'] or ingredient['stock_unit_id']
        factor = (1 if unit and unit[0] == source_unit else
                  conversion_factor(db, source_unit, unit[0]) if unit else None)
        if factor is None:
            missing.append(ingredient['name'] + ': cannot convert amount to ' + profile['basis_unit'])
            totals = dict.fromkeys(FIELDS)
            continue
        absent = [key for key in FIELDS if values.get(key) is None]
        if absent:
            missing.append(ingredient['name'] + ': missing ' + ', '.join(absent))
        scale = amount * factor / profile['basis_amount']
        for key in FIELDS:
            totals[key] = totals[key] + values[key] * scale if totals[key] is not None and values.get(key) is not None else None
            if totals[key] is not None and (not math.isfinite(totals[key]) or not math.isfinite(totals[key] / servings)):
                totals[key] = None
                missing.append(ingredient['name'] + ': amount is too large to calculate ' + key)
    if not ingredients:
        totals = dict.fromkeys(FIELDS)
        missing.append('No ingredients')
    batch = {k: v for k, v in totals.items() if v is not None}
    return ({k: v / servings for k, v in batch.items()} or None, batch or None,
            dict(complete=not missing, estimated=True, sources=sorted(sources), unresolved=missing))


def import_usda(db, file):
    """Read the two small USDA datasets without extracting archive paths."""
    import csv
    import io
    import zipfile

    with zipfile.ZipFile(file) as archive:
        if sum(i.file_size for i in archive.infolist()) > 200_000_000:
            raise ValueError('Use Foundation Foods or SR Legacy only (maximum 200 MB unzipped)')
        def records(name):
            matches = [n for n in archive.namelist() if n.split('/')[-1] == name]
            if len(matches) != 1:
                raise ValueError('Expected one ' + name)
            return csv.DictReader(io.TextIOWrapper(archive.open(matches[0]), encoding='utf-8-sig'))
        foods = {}
        for food in records('food.csv'):
            kind = {'foundation_food': 'Foundation Foods', 'sr_legacy_food': 'SR Legacy'}.get(food['data_type'])
            if kind:
                foods[int(food['fdc_id'])] = (food['description'], 'USDA ' + kind, {})
        if not foods:
            raise ValueError('No Foundation Foods or SR Legacy records found')
        energy_priority = {}
        for nutrient in records('food_nutrient.csv'):
            food = foods.get(int(nutrient['fdc_id']))
            key = USDA_NUTRIENTS.get(nutrient['nutrient_id'])
            if food and key and nutrient['amount'].strip():
                value = float(nutrient['amount'])
                if not math.isfinite(value):
                    raise ValueError('Invalid nutrient amount')
                # USDA carbohydrate-by-difference can be negative; treat it as unknown.
                if value < 0:
                    continue
                if key == 'calories_kcal':
                    # Prefer reported specific-factor energy over general-factor energy.
                    priority = {'1008': 1, '2047': 2, '2048': 3}[nutrient['nutrient_id']]
                    fid = int(nutrient['fdc_id'])
                    if priority < energy_priority.get(fid, 0):
                        continue
                    energy_priority[fid] = priority
                food[2][key] = value
        db.executemany('INSERT INTO nutrient_foods(fdc_id,description,source,nutrients) VALUES(?,?,?,?) '
                       'ON CONFLICT(fdc_id) DO UPDATE SET description=excluded.description, '
                       'source=excluded.source,nutrients=excluded.nutrients',
                       [(fid, desc, source, json.dumps(values)) for fid, (desc, source, values) in foods.items()])
        return len(foods)


def import_official_usda(db):
    """Download the small, public USDA Foundation and SR Legacy archives."""
    import io
    from urllib.request import Request, urlopen

    archives = (
        'https://fdc.nal.usda.gov/fdc-datasets/FoodData_Central_foundation_food_csv_2026-04-30.zip',
        'https://fdc.nal.usda.gov/fdc-datasets/FoodData_Central_sr_legacy_food_csv_2018-04.zip',
    )
    max_bytes = 20_000_000
    imported = 0
    for url in archives:
        request = Request(url, headers={'User-Agent': 'Larder food data'})
        with urlopen(request, timeout=30) as response:
            payload = response.read(max_bytes + 1)
        if len(payload) > max_bytes:
            raise ValueError('USDA archive exceeds the download limit')
        imported += import_usda(db, io.BytesIO(payload))
    return imported


def fetch_off_profile(code):
    """Fetch one exact barcode; normalized as-sold nutrients only."""
    from urllib.request import Request, urlopen

    request = Request('https://world.openfoodfacts.org/api/v2/product/' + code +
                      '.json?fields=code,product_name,nutrition_data_per,product_quantity_unit,nutriments',
                      headers={'User-Agent': 'Larder nutrition importer/1.0'})
    with urlopen(request, timeout=15) as response:
        payload = response.read(1_000_001)
    if len(payload) > 1_000_000:
        raise ValueError('Open Food Facts response is too large')
    data = json.loads(payload)
    if not isinstance(data, dict) or data.get('status') != 1:
        raise ValueError('Barcode not found in Open Food Facts')
    product = data.get('product')
    if not isinstance(product, dict) or str(product.get('code')) != code:
        raise ValueError('Open Food Facts did not return the exact saved barcode')
    data_per = product.get('nutrition_data_per')
    basis = {'100g': 'g', '100ml': 'ml'}.get(data_per) if isinstance(data_per, str) else None
    if basis is None:
        raise ValueError('Open Food Facts has no supported per-100g or per-100ml basis; enter the label manually')
    nutrients = product.get('nutriments')
    if not isinstance(nutrients, dict):
        raise ValueError('Open Food Facts has no nutrient data')

    def value(key, factor=1):
        raw = nutrients.get(key + '_100g')
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            return None
        try:
            number = float(raw) * factor
        except (ValueError, OverflowError):
            return None
        return number if math.isfinite(number) and 0 <= number <= 1_000_000_000 else None

    values = {field: value(key) for field, key in (
        ('protein_g', 'proteins'), ('carbohydrate_g', 'carbohydrates'),
        ('sugars_g', 'sugars'), ('fat_g', 'fat'),
        ('saturated_fat_g', 'saturated-fat'), ('fibre_g', 'fiber'))}
    values['sodium_mg'] = value('sodium', 1000)
    energy = value('energy-kcal')
    if energy is None:
        energy = value('energy-kj', 1 / 4.184)
    if energy is None:
        energy = value('energy', 1 / 4.184)
    values['calories_kcal'] = energy
    title = str(product.get('product_name') or 'Product')[:300]
    return dict(values=values, basis_unit=basis,
                source=f'Open Food Facts: {title} (barcode {code}) https://world.openfoodfacts.org/product/{code}')
