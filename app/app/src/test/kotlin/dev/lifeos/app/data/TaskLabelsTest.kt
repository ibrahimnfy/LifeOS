package dev.lifeos.app.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.LocalDate

class TaskLabelsTest {
    private val today = LocalDate.of(2027, 1, 15)
    private fun task(id: String, due: String? = null, project: String? = null, course: String? = null) =
        Task(id, "Sample $id", due = due, project = project, course = course)

    private fun layout(vararg tasks: Task) = TaskLabels.layout(tasks.toList(), today) { it.course ?: it.project }

    @Test
    fun `a label's id is the computer's`() {
        assertEquals("gunes-enerjisi", TaskLabels.id("Güneş Enerjisi"))
        assertEquals("is-cagri", TaskLabels.id("  İş / Çağrı "))
        assertEquals("isik-cagi", TaskLabels.id("Işık çağı"))
        assertNull(TaskLabels.id("—"))
        assertNull(TaskLabels.id(""))
    }

    @Test
    fun `a typed name has no marks of the task file`() {
        assertEquals("ab c", TaskLabels.typed("a(b)|^\nc".replace("\n", " ")))
        assertEquals(TaskLabels.MAX_NAME, TaskLabels.typed("x".repeat(200)).length)
    }

    @Test
    fun `today holds overdue and today's tasks of every label, overdue first`() {
        val found = layout(task("a", "2027-01-15"), task("b", "2027-01-10", project = "p"), task("c", "2027-01-16"))
        assertEquals(listOf("b", "a"), found.today.map { it.id })
    }

    @Test
    fun `this week shows every task of the next seven days, with or without a label`() {
        val found = layout(
            task("a", "2027-01-22", project = "p"), task("b", "2027-01-16"), task("c", "2027-01-23"), task("d", "2027-01-15"),
        )
        assertEquals(listOf("b", "a"), found.week.map { it.id })
        assertEquals(listOf("c"), found.later.map { it.id })
    }

    @Test
    fun `later and no date hold only tasks without a label`() {
        val found = layout(task("a", "2027-03-01", project = "p"), task("b", "2027-03-02"), task("c"), task("d", course = "Course"))
        assertEquals(listOf("b"), found.later.map { it.id })
        assertEquals(listOf("c"), found.noDate.map { it.id })
    }

    @Test
    fun `a label's row counts its open tasks and knows the nearest date`() {
        val found = layout(
            task("a", project = "p"), task("b", "2027-02-01", project = "p"), task("c", "2027-01-20", project = "p"),
            task("d", course = "Course"), task("e", "2027-01-18", project = "q"),
        )
        assertEquals(listOf("p:q", "p:p", "c:Course"), found.groups.map { it.key })
        val p = found.groups.first { it.key == "p:p" }
        assertEquals(listOf("c", "b", "a"), p.tasks.map { it.id })
        assertEquals(LocalDate.of(2027, 1, 20), p.nearest)
        assertNull(found.groups.last().nearest)
    }

    @Test
    fun `nothing open is an empty screen`() {
        assertTrue(layout().empty)
    }

    @Test
    fun `names come from the computer and from writes still waiting`() {
        val waiting = OutboxItem("i1", OutboxItem.Kind.TASK, 0, text = "x", label = "Yeni Grup")
        val names = TaskLabels.names(listOf(TaskLabel("old", "Old one")), listOf(waiting))
        assertEquals(mapOf("yeni-grup" to "Yeni Grup", "old" to "Old one"), names)
        assertEquals("Reading list", TaskLabels.projectName("reading-list", names))
    }

    @Test
    fun `a waiting label edit shows on the task`() {
        val edit = OutboxItem("i2", OutboxItem.Kind.TASK_EDIT, 0, text = "Sample a", taskId = "a", label = "Yeni Grup")
        val clear = OutboxItem("i3", OutboxItem.Kind.TASK_EDIT, 0, text = "Sample b", taskId = "b", label = "")
        val open = TaskLists.open(listOf(task("a"), task("b", project = "p")), listOf(edit, clear))
        assertEquals(listOf("yeni-grup", null), open.map { it.project })
    }
}
