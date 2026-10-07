-- TODO: Return the total credits of the courses a student is enrolled in or has completed.
-- Withdrawn courses do not count. Return 0 when the student has no such courses.
CREATE OR REPLACE FUNCTION practice01.total_credits(p_student_id bigint)
RETURNS integer
LANGUAGE SQL
STABLE
AS $$
    SELECT COALESCE(SUM(c.credits), 0)
    FROM practice01.enrollments e
    JOIN practice01.courses c ON e.course_id = c.id
    WHERE e.student_id = p_student_id AND e.status != 'withdrawn';
$$;


