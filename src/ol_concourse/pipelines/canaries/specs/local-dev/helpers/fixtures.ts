/**
 * The seeded content the local-dev journeys depend on. Keep the table in
 * ../README.md in step with this file.
 *
 * Unlike a deployed canary's fixtures, these are not bets on live content. A
 * local-dev stack is seeded from code, so each constant here names what a seed
 * command creates, and a missing one means a seed was not run or has changed.
 */

/**
 * The course the enroll-and-start journey takes, as MITx Online's readable id.
 *
 * Two seeds have to agree on it, one per side of the hand-off:
 *
 * - MITx Online's `seed_local_instance` (Tilt resource `seed-mitxonline-instance`)
 *   creates the course with the run `course-v1:OpenedX+DemoX+DemoCourse`, open
 *   now, with dates it sets itself, so the run never ages out of enrollment.
 * - lehrer's `demo_course` bootstrap step (Tilt resource `edxapp-demo-course`)
 *   imports openedx-demo-course into the LMS, which declares that same id.
 *
 * MITx Online seeded the old devstack id, `course-v1:edX+DemoX+Demo_Course`,
 * until mitodl/mitxonline's "Seed the demo course under the id the LMS
 * imports". A stack seeded before that keeps the old course and has no
 * OpenedX one until the seed runs again. MITx Online's other seeded course,
 * `course-v1:edX+E2E-101`, has no courseware in the LMS at all.
 */
export const COURSE_READABLE_ID = "course-v1:OpenedX+DemoX"

/**
 * Domain for the journey's throwaway learner addresses. `.test` is reserved
 * (RFC 2606) and never resolves, and Mailpit captures the mail regardless, so
 * nothing the realm sends can reach a real mailbox.
 */
export const LEARNER_EMAIL_DOMAIN = "canary.test"
