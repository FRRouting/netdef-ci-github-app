#  SPDX-License-Identifier: BSD-2-Clause
#
#  timeout_execution.rb
#  Part of NetDEF CI System
#
#  This class handles the timeout execution logic for a given CheckSuite.
#  It checks if the CheckSuite has finished or if it needs to be rescheduled
#  or handled by the watchdog process.
#
#  Methods:
#  - timeout(check_suite_id): Main method to handle the timeout logic for a CheckSuite.
#  - watchdog(check_suite): Handles the CheckSuite if it is considered hanged.
#  - rescheduling(check_suite_id): Reschedules the timeout execution for a CheckSuite.
#
#  Example usage:
#    - TimeoutExecution.timeout(check_suite_id)
#    - TimeoutExecution.delay(...).timeout(check_suite_id)
#
#  Copyright (c) 2024 by
#  Network Device Education Foundation, Inc. ("NetDEF")
#
#  frozen_string_literal: true

require_relative '../config/setup'

class TimeoutExecution
  # An execution still open this long after it was created is left to the watchdog: the chain stops.
  MAX_AGE = 7 * 24 * 60 * 60 # seconds

  class << self
    ##
    # Handles the timeout logic for a given CheckSuite.
    # Logs the timeout execution and checks if the CheckSuite has finished.
    # If the CheckSuite has not finished and the last job update was more than 2 hours ago,
    # it calls the watchdog method. Otherwise, it reschedules the timeout execution.
    #
    # @param [Integer] check_suite_id The ID of the CheckSuite to handle.
    # @return [Boolean] Returns false if the CheckSuite has finished or if it is rescheduled.
    def timeout(check_suite_id)
      @logger = GithubLogger.instance.create('timeout_execution_worker.log', Logger::INFO)
      check_suite = CheckSuite.find(check_suite_id)

      @logger.info("Timeout execution for check_suite_id: #{check_suite_id} -> finished? #{check_suite.finished?}")

      return false if check_suite.finished?
      return watchdog(check_suite) if last_update(check_suite) < 2.hour.ago.utc

      @logger.info("Rescheduling check_suite_id: #{check_suite_id}")
      rescheduling(check_suite_id)
    end

    ##
    # Returns the last time the CheckSuite was updated, falling back to the
    # CheckSuite itself when it has no CI jobs yet.
    #
    # @param [CheckSuite] check_suite The CheckSuite to inspect.
    # @return [Time] The last update time.
    def last_update(check_suite)
      check_suite.last_job_updated_at_timer || check_suite.updated_at
    end

    ##
    # Handles the CheckSuite if it is considered hanged.
    # Calls the finished method of Github::PlanExecution::Finished with the hanged flag set to true.
    #
    # @param [CheckSuite] check_suite The CheckSuite to handle.
    # Nothing else schedules the chain again, so an error (GitHub or Bamboo down) or an execution the forced
    # close could not finish must not end it: it runs again in 30 minutes.
    def watchdog(check_suite)
      PrometheusMetrics::CI_TIMEOUTS.increment

      result =
        Github::PlanExecution::Finished
        .new({ 'check_suite_id' => check_suite.id, 'hanged' => true })
        .finished

      keep_watching(check_suite)

      result
    rescue StandardError => e
      @logger.error("Forced close of check_suite_id #{check_suite.id} failed: #{e.class} #{e.message}")
      keep_watching(check_suite)

      nil
    end

    def keep_watching(check_suite)
      return if check_suite.reload.finished? or check_suite.created_at < MAX_AGE.seconds.ago

      rescheduling(check_suite.id)
    end

    ##
    # Reschedules the timeout execution for a given CheckSuite.
    # Logs the rescheduling and deletes any existing delayed jobs for the CheckSuite.
    # Schedules a new timeout execution to run 30 minutes from now.
    #
    # @param [Integer] check_suite_id The ID of the CheckSuite to reschedule.
    def rescheduling(check_suite_id)
      TimeoutExecution
        .delay(run_at: 30.minute.from_now.utc, queue: 'timeout_execution')
        .timeout(check_suite_id)

      nil
    end
  end
end
