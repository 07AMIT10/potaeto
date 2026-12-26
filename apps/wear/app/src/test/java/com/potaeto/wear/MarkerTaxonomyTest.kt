package com.potaeto.wear

import com.potaeto.wear.acquisition.MarkerTaxonomy
import com.potaeto.wear.acquisition.PendingMarker
import com.potaeto.wear.acquisition.PendingMarkerQueue
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

class MarkerTaxonomyTest {

    @Rule
    @JvmField
    val tmp = TemporaryFolder()

    @Test
    fun `taxonomy codes match the canonical table`() {
        assertEquals(1.0f, MarkerTaxonomy.CODE_USER_TAG, 0f)
        assertEquals(setOf(2f, 3f, 4f, 5f, 6f, 7f), MarkerTaxonomy.FUSION_RESERVED_CODES)
        assertEquals(
            setOf(10f, 11f, 12f, 13f, 14f, 15f, 16f, 17f, 18f, 19f),
            MarkerTaxonomy.LIFESTYLE_CODES,
        )
        assertEquals(
            setOf(90f, 91f, 92f, 93f, 94f),
            MarkerTaxonomy.CALIBRATION_CODES,
        )
        assertEquals(
            listOf(90f, 91f, 92f, 93f, 94f),
            MarkerTaxonomy.CALIBRATION_STEPS.map { it.code },
        )
    }

    @Test
    fun `lifestyle and calibration codes never overlap fusion reserved codes`() {
        val allTags = MarkerTaxonomy.LIFESTYLE_CODES + MarkerTaxonomy.CALIBRATION_CODES + MarkerTaxonomy.CODE_USER_TAG
        assertTrue(allTags.intersect(MarkerTaxonomy.FUSION_RESERVED_CODES).isEmpty())
        assertTrue(MarkerTaxonomy.LIFESTYLE_CODES.intersect(MarkerTaxonomy.CALIBRATION_CODES).isEmpty())
        assertEquals(allTags.size, allTags.toSet().size)
        assertTrue(MarkerTaxonomy.FUSION_RESERVED_CODES.all { it in 2f..7f })
        assertFalse(MarkerTaxonomy.LIFESTYLE_CODES.any { it in 2f..7f })
        assertFalse(MarkerTaxonomy.CALIBRATION_CODES.any { it in 2f..7f })
    }

    @Test
    fun `labels are human readable for every code`() {
        assertEquals("user_tag", MarkerTaxonomy.labelFor(1f))
        assertEquals("meal", MarkerTaxonomy.labelFor(10f))
        assertEquals("caffeine", MarkerTaxonomy.labelFor(11f))
        assertEquals("sleep_start", MarkerTaxonomy.labelFor(12f))
        assertEquals("wake_up", MarkerTaxonomy.labelFor(13f))
        assertEquals("walk_start", MarkerTaxonomy.labelFor(14f))
        assertEquals("walk_end", MarkerTaxonomy.labelFor(15f))
        assertEquals("stressed", MarkerTaxonomy.labelFor(16f))
        assertEquals("headache", MarkerTaxonomy.labelFor(17f))
        assertEquals("meds", MarkerTaxonomy.labelFor(18f))
        assertEquals("voice_note", MarkerTaxonomy.labelFor(19f))
        assertEquals("calib_tight_wrist", MarkerTaxonomy.labelFor(90f))
        assertEquals("calib_loose_wrist", MarkerTaxonomy.labelFor(91f))
        assertEquals("calib_desk_flat", MarkerTaxonomy.labelFor(92f))
        assertEquals("calib_air", MarkerTaxonomy.labelFor(93f))
        assertEquals("calib_stationary", MarkerTaxonomy.labelFor(94f))
        assertEquals("unknown_99", MarkerTaxonomy.labelFor(99f))
    }

    @Test
    fun `pending marker queue round trips JSON lines and drains`() {
        val file = File(tmp.root, "files/pending_markers.jsonl")
        PendingMarkerQueue.enqueue(file, MarkerTaxonomy.CODE_MEAL, 1_700_000_000_000L, "system")
        PendingMarkerQueue.enqueue(file, MarkerTaxonomy.CODE_VOICE_NOTE, 1_700_000_005_000L, "server_corrected")
        assertEquals(2, PendingMarkerQueue.count(file))
        assertTrue(file.exists())

        val drained = PendingMarkerQueue.drainAll(file)
        assertEquals(
            listOf(
                PendingMarker(10f, 1_700_000_000_000L, "system"),
                PendingMarker(19f, 1_700_000_005_000L, "server_corrected"),
            ),
            drained,
        )
        assertEquals(0, PendingMarkerQueue.count(file))
        assertFalse(file.exists())
        assertTrue(PendingMarkerQueue.drainAll(file).isEmpty())
    }

    @Test
    fun `pending marker queue ignores malformed lines and missing file`() {
        val file = File(tmp.root, "bad.jsonl")
        assertTrue(PendingMarkerQueue.drainAll(file).isEmpty())
        assertEquals(0, PendingMarkerQueue.count(file))
        file.writeText("not-json\n{\"code\":90,\"utc_ms\":123,\"clock_source\":\"untrusted\"}\n")
        val drained = PendingMarkerQueue.drainAll(file)
        assertEquals(listOf(PendingMarker(90f, 123L, "untrusted")), drained)
        assertFalse(file.exists())
    }
}
