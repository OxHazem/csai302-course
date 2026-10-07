-- TODO: Reserve one seat in the course when a new enrollment is inserted.
-- Test a course with a free seat and a course that is full.
CREATE OR REPLACE FUNCTION practice01.reserve_course_seat()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN

    UPDATE practice01.courses
    SET available_seats = available_seats - 1
    WHERE course_id = NEW.course_id
      AND available_seats > 0;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Course % is full or does not exist', NEW.course_id;
    END IF;

    RETURN NEW;

END;
$$;

-- TODO: Create a trigger that calls practice01.reserve_course_seat().


CREATE TRIGGER trg_reserve_course_seat
BEFORE INSERT ON practice01.enrollments
FOR EACH ROW
EXECUTE FUNCTION practice01.reserve_course_seat();