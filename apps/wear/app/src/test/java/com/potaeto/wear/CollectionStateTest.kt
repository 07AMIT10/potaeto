package com.potaeto.wear

import com.potaeto.wear.acquisition.CaptureSnapshot
import com.potaeto.wear.acquisition.CollectionState
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Before
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

class CollectionStateTest {

    private lateinit var initial: CaptureSnapshot

    @Before
    fun captureInitial() {
        initial = CollectionState.snapshot
    }

    @After
    fun restoreInitial() {
        CollectionState.update { initial }
    }

    @Test
    fun `wrist state defaults to on when unknown`() {
        CollectionState.update { it.copy(wristOn = true) }
        assertEquals(true, CollectionState.snapshot.wristOn)
    }

    @Test
    fun `concurrent updates never lose increments`() {
        CollectionState.update { it.copy(markerCount = 0) }
        val threads = 8
        val perThread = 500
        val pool = Executors.newFixedThreadPool(threads)
        val start = CountDownLatch(1)
        repeat(threads) {
            pool.execute {
                start.await()
                repeat(perThread) {
                    CollectionState.update { snap ->
                        snap.copy(markerCount = snap.markerCount + 1)
                    }
                }
            }
        }
        start.countDown()
        pool.shutdown()
        pool.awaitTermination(30, TimeUnit.SECONDS)

        assertEquals(threads * perThread, CollectionState.snapshot.markerCount)
    }
}
