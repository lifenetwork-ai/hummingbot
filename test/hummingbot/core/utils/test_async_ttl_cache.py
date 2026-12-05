import asyncio
import unittest
from unittest.mock import patch
from weakref import ref

from cachetools import TTLCache

from hummingbot.core.utils import async_ttl_cache


class AsyncTTLCacheUnitTest(unittest.TestCase):

    def test_async_ttl_cache(self):
        now = 0

        def clock():
            return now

        with patch('hummingbot.core.utils.cachetools.TTLCache', side_effect=lambda **options: TTLCache(timer=clock, **options)):
            @async_ttl_cache(ttl=3, maxsize=1)
            async def get_timestamp():
                return clock()

        run = asyncio.get_event_loop().run_until_complete
        ret_1 = run(get_timestamp())
        ret_2 = run(get_timestamp())
        self.assertEqual(ret_1, ret_2)
        now += 2
        ret_3 = run(get_timestamp())
        self.assertEqual(ret_2, ret_3)
        now += 2
        ret_4 = run(get_timestamp())
        self.assertGreater(ret_4, ret_3)

    def test_reused_instance_representation_does_not_reuse_cached_result(self):
        class Source:
            def __init__(self, price):
                self.price = price

            def __repr__(self):
                return 'Source at a reused address'

            @async_ttl_cache()
            async def get_price(self):
                return self.price

        async def read():
            original = Source(10)
            self.assertEqual(10, await original.get_price())
            original_ref = ref(original)
            del original
            self.assertIsNone(original_ref())

            replacement = Source(20)
            self.assertEqual(20, await replacement.get_price())
            replacement.price = 30
            self.assertEqual(20, await replacement.get_price())

        asyncio.get_event_loop().run_until_complete(read())
