"""Exercise the package's CPU prefix, allocator and sizing invariants."""
import reference as r


def invariants():
    key = dict(model='model@1', tokenizer='tok@1', adapter='none', position='rope@1', dtype='fp16', tenant='alice')
    spec = dict(identity=key, tokens=[1, 2, 9], entries=[dict(identity=key, tokens=[1, 2, 3])])
    yield 'shared-prefix', r.prefix(spec)['matched_tokens'] == 2, 'Expected two matching prefix tokens'
    for field in key:
        changed = dict(key)
        changed[field] += 'changed'
        matched = r.prefix(dict(spec, identity=changed))['matched_tokens']
        yield f'identity-{field}', matched == 0, f'Expected zero matching tokens after changing {field}'
    invalidated = r.prefix(dict(spec, invalidated_models=['model@1']))
    yield 'prefix-invalidation', invalidated['matched_tokens'] == 0, 'Expected invalidation to clear the prefix match'

    pool = r.PagePool(4, 4)
    pool.create('a', [1, 2])
    pool.share('a', 'b')
    pool.append('b', 3)
    yield 'copy-on-write', pool.read('a') == [1, 2] and pool.read('b') == [1, 2, 3], 'Only the writer should gain a token'
    yield 'page-references', sorted(v['refs'] for v in pool.pages.values()) == [1, 1], 'Expected one owner per page'
    try:
        pool.evict(pool.owners['a'][0])
    except ValueError:
        rejected = True
    else:
        rejected = False
    yield 'no-inflight-eviction', rejected, 'Expected eviction of a referenced page to raise ValueError'
    pool.release('a')
    pool.release('b')
    yield 'release-refcounts', pool.pages == {}, 'Expected both released pages to be freed'

    limited = r.PagePool(1, 4)
    limited.create('a', [1])
    limited.share('a', 'b')
    try:
        limited.append('b', 2)
    except ValueError:
        rejected = True
    else:
        rejected = False
    yield 'page-limit', rejected, 'Expected the second allocation to exceed the one-page limit'
    yield ('allocation-failure-atomicity', limited.read('a') == limited.read('b') == [1] and limited.pages[0]['refs'] == 2,
           'Expected both owners and the shared tokens to survive allocation failure')
    limited.release('b')
    limited.append('a', 2)
    yield 'exclusive-append', limited.read('a') == [1, 2], 'Expected the sole owner to append in place'

    mla = dict(layout='mla', layers=2, tokens=3, latent_dim=4, rope_dim=2)
    estimate = r.estimate(dict(mla, bits=16))
    yield ('mla-storage-formula', estimate['logical_bytes'] == 72 and not estimate['approximate_quantization'],
           'Expected 72 exact bytes for the FP16 MLA fixture')
    mha = r.estimate(dict(layout='mha', layers=2, tokens=3, bits=16, kv_heads=4, head_dim=2))
    yield 'mha-storage-formula', mha['logical_bytes'] == 192, 'Expected 192 bytes for the FP16 MHA fixture'
    quant = r.estimate(dict(mla, bits=4, group_size=8, scale_bytes=2))
    yield ('quantized-size-and-scale-overhead',
           (quant['payload_bytes'], quant['scale_bytes'], quant['logical_bytes']) == (18, 10, 28),
           'Expected 18 payload bytes and 10 scale bytes, totaling 28')
    yield ('quantized-admission', quant['approximate_quantization'] and not quant['admission_authorized'],
           'Expected the approximate estimate to withhold admission')

    large = r.estimate(dict(layout='mha', layers=1023, tokens=9999999, batch=9999, bits=3,
                            kv_heads=1023, head_dim=8191, group_size=63, scale_bytes=2))
    elements = 1023 * 9999999 * 9999 * 2 * 1023 * 8191
    whole, rem = divmod(elements * 3, 8)
    yield ('large-payload', large['payload_bytes'] == whole + bool(rem) == 642844572747743796780,
           'Compared the large payload with the independent integer ceiling')
    whole, rem = divmod(elements, 63)
    yield 'large-scales', large['scale_bytes'] == (whole + bool(rem)) * 2, 'Compared scale storage with the integer ceiling'
    yield ('large-total', large['logical_bytes'] == large['payload_bytes'] + large['scale_bytes'],
           'Compared logical bytes with the sum of payload and scale storage')


def verify():
    checks = []
    for name, passed, detail in invariants():
        checks.append(dict(name=name, stage='native CC execution', status='pass' if passed else 'fail', detail=detail))
        if not passed:
            break
    done = checks[-1]['status'] == 'pass'
    result = dict(passed=done, checks=[row['name'] for row in checks], scope='CPU reference only', factory_qualification=False)
    return dict(done=done, checks=checks, result=result)
