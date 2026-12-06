"""Outer length sampling for the GUI; the fixed-length searches stay unchanged."""

from copy import deepcopy
import math
import traceback

from Noise_Design.SLiCAPmosNoise import DESIGN_STRATEGIES, OBJECTIVE_TIE_ATOL, OBJECTIVE_TIE_RTOL


def scan_enabled(settings):
    value = settings.get('scan_enabled', False)
    if isinstance(value, bool):
        return value
    if value in ('True', 'true', '1'):
        return True
    if value in ('False', 'false', '0'):
        return False
    raise ValueError('scan_enabled must be true or false.')


def length_plan(settings, lower, upper):
    if not scan_enabled(settings):
        try:
            length = float(settings['l_spec'])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError('Enter a valid fixed L.') from exc
        if not math.isfinite(length) or not lower <= length <= upper:
            raise ValueError('L must be within the process length bounds.')
        return [length]
    try:
        start, stop = float(settings['scan_start']), float(settings['scan_stop'])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError('Enter valid L scan endpoints.') from exc
    count = settings['scan_points']
    if isinstance(count, bool) or not isinstance(count, int) or count < 2:
        raise ValueError('Use an integer number of L samples, at least 2.')
    if not all(math.isfinite(value) for value in (start, stop)) or not 0 < lower <= start < stop <= upper:
        raise ValueError('Use L_min <= scan start < scan stop <= L_max.')
    spacing = settings['scan_spacing']
    if spacing == 'linear':
        values = [start+(stop-start)*index/(count-1) for index in range(count)]
    elif spacing == 'log':
        values = [math.exp(math.log(start)+(math.log(stop)-math.log(start))*index/(count-1))
                  for index in range(count)]
    else:
        raise ValueError('L sampling must be linear or log.')
    values[0], values[-1] = start, stop
    return values


def _usable(row, key, length):
    try:
        if not all(math.isfinite(float(row[name])) for name in ('id', 'w', 'l', 'search_objective')):
            return False
        if row['w'] <= 0 or row['l'] <= 0 or row['id'] == 0:
            return False
        if not math.isclose(float(row['l']), length, rel_tol=1e-9, abs_tol=1e-18):
            return False
        if any(row.get(name) is False for name in
               ('current_budget_pass', 'area_budget_pass', 'geometry_pass', 'vgs_pass')):
            return False
        if key != 'rms_min_budget_L' and any(row.get(name) is False for name in
                                           ('model_feasible', 'model_noise_pass')):
            return False
    except (TypeError, ValueError, KeyError):
        return False
    return True


def aggregate_lengths(samples, settings):
    results, statuses = {}, {}
    for _, key in DESIGN_STRATEGIES:
        points = [(index, sample['results'].get(key)) for index, sample in enumerate(samples)
                  if not sample['error'] and _usable(sample['results'].get(key) or {}, key, sample['l'])]
        nonfinite = next((sample['statuses'].get(key, {}).get('status') for sample in samples
                         if sample['statuses'].get(key, {}).get('status') in
                         ('unbounded_objective', 'no_finite_minimum')), None)
        if nonfinite:
            results[key] = None
            statuses[key] = dict(status=nonfinite,
                reason='A sampled L has no attained finite optimum; no finite scan optimum is reported.')
            continue
        if not points:
            results[key] = None
            statuses[key] = dict(status='no_candidate',
                                 reason='No valid candidate was found at the sampled lengths.')
            continue
        sign = -1 if key == 'area_max_L' else 1
        primary = min(sign*float(row['search_objective']) for _, row in points)
        secondary = ('area' if key == 'ids_min_L' else
                     'id' if key in ('area_min_L', 'area_max_L') else None)
        tolerance = OBJECTIVE_TIE_ATOL+OBJECTIVE_TIE_RTOL*abs(primary) if secondary else 0.
        tied = [(index, row) for index, row in points
                if sign*float(row['search_objective']) <= primary+tolerance]
        def rank(point):
            index, row = point
            cost = (float(row['w'])*float(row['l']) if secondary == 'area' else
                    abs(float(row['id'])) if secondary == 'id' else 0.)
            return cost, sign*float(row['search_objective']), float(row['l']), index
        index, row = min(tied, key=rank)
        selected = deepcopy(row)
        selected['length_scan'] = deepcopy(settings)
        selected['length_selection'] = dict(method='sampled_L', sample_index=index,
            primary_best=sign*primary, primary_tolerance=tolerance, secondary_key=secondary)
        results[key] = selected
        statuses[key] = deepcopy(samples[index]['statuses'].get(key, {}))
    return results, statuses


def run_length_design(project, settings, progress=None):
    settings = deepcopy(settings)
    settings['scan_enabled'] = scan_enabled(settings)
    lengths = length_plan(settings, project.l_min, project.l_max)
    samples = []
    for index, length in enumerate(lengths):
        error = None
        try:
            project.MOS_design(l_spec=length)
        except Exception:
            error = traceback.format_exc()
            print(error)
        rows = {}
        for _, key in DESIGN_STRATEGIES:
            row = (getattr(project, 'results', {}) or {}).get(key)
            # Spectra are collected after explicit verification, not for each L.
            rows[key] = deepcopy({name: value for name, value in row.items()
                                  if name not in ('s_u', 's_w')}) if row and not error else None
        samples.append(dict(l=length, results=rows,
            statuses=deepcopy(getattr(project, 'strategy_status', {}) or {}) if not error else {},
            diagnostics=deepcopy(getattr(project, 'search_diagnostics', []) or []) if not error else [], error=error))
        if settings['scan_enabled']:
            print(f'L scan {index+1}/{len(lengths)}: L={length:.9g} m')
        if progress is not None:
            progress(index+1, len(lengths), length)
    if settings['scan_enabled']:
        results, statuses = aggregate_lengths(samples, settings)
    else:
        results, statuses = deepcopy(samples[0]['results']), deepcopy(samples[0]['statuses'])
    return dict(settings=settings, lengths=lengths, samples=samples, results=results, statuses=statuses,
                has_results=any(row for row in results.values()),
                errors=sum(sample['error'] is not None for sample in samples))
