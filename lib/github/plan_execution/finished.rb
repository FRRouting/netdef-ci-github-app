#  SPDX-License-Identifier: BSD-2-Clause
#
#  check_suite_finished.rb
#  Part of NetDEF CI System
#
#  This class handles the logic for determining if a CheckSuite has finished execution.
#  It interacts with the Bamboo CI system to fetch the build status and updates the CheckSuite accordingly.
#
#  Methods:
#  - initialize(payload): Initializes the Finished class with the given payload.
#  - finished: Main method to handle the completion logic for a CheckSuite.
#  - fetch_build_status: Fetches the build status from Bamboo CI.
#  - in_progress?(build_status): Checks if the CI build is still in progress.
#
#  Example usage:
#    Github::PlanExecution::Finished.new(payload).finished
#
#  Copyright (c) 2024 by
#  Network Device Education Foundation, Inc. ("NetDEF")
#
#  frozen_string_literal: true

require_relative '../../slack_bot/slack_bot'
require_relative '../../github/build/action'
require_relative '../../github/build/summary'

module Github
  module PlanExecution
    class Finished
      include BambooCi::Api

      AUTH_REFUSED = [401, 403].freeze
      # lifeCycleState of a build Bamboo no longer runs: completed, or stopped before its jobs ran.
      OVER_STATES = %w[Finished NotBuilt].freeze

      ##
      # Initializes the Finished class with the given payload.
      #
      # @param [Hash] payload The payload containing information about the CheckSuite.
      def initialize(payload)
        @check_suite = fetch_check_suite(payload)

        @logger = GithubLogger.instance.create('github_plan_execution_finished.log', Logger::INFO)
        @hanged = payload['hanged'] || false
      end

      ##
      # Main method to handle the completion logic for a CheckSuite.
      # Fetches the CI execution status and updates the CheckSuite accordingly.
      #
      # @return [Array] An array containing the status code and message.
      def finished
        @logger.info ">>> Check Suite: #{@check_suite.inspect}"

        return [404, 'Check Suite not found'] if @check_suite.nil?

        @failed_updates = []
        fetch_ci_execution
        build_status = fetch_build_status

        @logger.info ">>> build_status: #{build_status.inspect}. Hanged? #{@hanged}"

        return [200, 'Still running'] if !@hanged and in_progress?(build_status)

        check_stages
        clear_deleted_jobs
        update_all_stages

        [200, 'Finished']
      end

      ##
      # Fetches the build status from Bamboo CI.
      #
      # @return [Hash] The build status.
      def fetch_build_status
        get_request_with_status(URI(bamboo_url("/rest/api/latest/result/status/#{@check_suite.bamboo_ci_ref}")))
      end

      ##
      # Checks if the CI build is still in progress.
      #
      # @param [Hash] build_status The build status.
      # @return [Boolean] Returns true if the build is still in progress, false otherwise.
      def in_progress?(build_status)
        # The status probe answers 404 once the build is over, but any other answer (refused credentials, error
        # page, timeout) kept a finished execution open for good. The build result read just before settles it.
        return false if build_over?

        # Bamboo unreachable or unexpected answer: assume it is still running
        return true unless build_status.is_a?(Hash)

        @logger.info ">>> ci_stopped?: #{ci_stopped?(build_status)}"
        @logger.info ">>> ci_hanged?: #{ci_hanged?(build_status)}"

        return false if ci_hanged?(build_status)
        return false if build_status['currentStage'].to_s.casecmp('final').zero?

        true
      end

      private

      def build_over?
        @result.is_a?(Hash) and OVER_STATES.include?(@result['lifeCycleState'])
      end

      ##
      # Looks up the CheckSuite by Bamboo reference, falling back to the ID.
      # A missing key must not turn into `IS NULL`, which would match an unrelated suite.
      #
      # @param [Hash] payload The payload containing 'bamboo_ref' and/or 'check_suite_id'.
      # @return [CheckSuite, nil] The CheckSuite found or nil.
      def fetch_check_suite(payload)
        bamboo_ref = payload['bamboo_ref']
        check_suite_id = payload['check_suite_id']

        return CheckSuite.where(bamboo_ci_ref: bamboo_ref).last if bamboo_ref.present?
        return CheckSuite.find_by(id: check_suite_id) if check_suite_id.present?

        nil
      end

      ##
      # Updates the status of all stages for the CheckSuite.
      # Builds a summary for the last stage's last job.
      def update_all_stages
        last_stage =
          Stage
          .joins(:configuration)
          .where(check_suite: @check_suite)
          .max_by { |stage| stage.configuration.position }

        return if last_stage.nil? or last_stage.jobs.last.nil?

        build_summary(last_stage.jobs.last)
      end

      ##
      # Moves all tests that no longer exist in BambooCI to the skipped state.
      # A job whose update just failed still exists in Bamboo: it stays open so the next run reads its result again.
      def clear_deleted_jobs
        github_check = Github::Check.new(@check_suite)

        @check_suite.ci_jobs.where(status: %w[queued in_progress]).where.not(id: @failed_updates).each do |ci_job|
          ci_job.skipped(github_check)
        end
      end

      ##
      # Checks if the CI build has stopped.
      #
      # @param [Hash] build_status The build status.
      # @return [Boolean] Returns true if the build has stopped, false otherwise.
      # A 401/403 is Bamboo refusing the credentials (missing scope, revoked token), not a deleted build.
      def ci_stopped?(build_status)
        build_status.key?('message') and !build_status.key?('finished') and !auth_refused?(build_status)
      end

      # The HTTP status is authoritative; the body's own 'status-code' is only present on some Bamboo errors.
      def auth_refused?(build_status)
        build_status.values_at('http-status', 'status-code').any? { |code| AUTH_REFUSED.include?(code.to_i) }
      end

      ##
      # Checks if the CI build has hanged.
      #
      # @param [Hash] build_status The build status.
      # @return [Boolean] Returns true if the build has hanged, false otherwise.
      def ci_hanged?(build_status)
        return true if ci_stopped?(build_status)

        build_status.dig('progress', 'percentageCompleted').to_f >= 2.0
      end

      ##
      # Updates the status of a stage based on the CI job result.
      #
      # @param [CiJob] ci_job The CI job to update.
      # @param [Hash] result The result of the CI job.
      # @param [Github::Check] github The Github check instance.
      def update_stage_status(ci_job, result, github)
        return if ci_job.nil?
        return correct_reported_success(ci_job, github) if failed_after_success?(ci_job, result)
        return if ci_job.finished? && !ci_job.job_ref.nil?

        update_ci_job_status(github, ci_job, result['state'])
      end

      # The hook runs as a task inside the job, so a later task (e.g. packing the source in Checkout Code) can
      # still fail the job in Bamboo after it reported success. Bamboo's result is final once the build is over.
      def failed_after_success?(ci_job, result)
        ci_job.success? and result['state'] == 'Failed'
      end

      # The stage summary then fails the stage and, when it is mandatory, cancels the next ones as never run,
      # instead of the next stage reporting its jobs that Bamboo never started as failures.
      def correct_reported_success(ci_job, github)
        @logger.warn ">>> #{ci_job.job_ref} reported success but Bamboo says Failed: marking it as failure"

        ci_job.failure(github, output: create_output_message(ci_job), agent: 'WatchDog')
        slack_notify_failure(ci_job)
        build_summary(ci_job)
      end

      ##
      # Updates the status of a CI job based on the state.
      #
      # @param [Github::Check] github_check The Github check instance.
      # @param [CiJob] ci_job The CI job to update.
      # @param [String] state The state of the CI job.
      def update_ci_job_status(github_check, ci_job, state)
        ci_job.enqueue(github_check) if ci_job.job_ref.nil?

        output = create_output_message(ci_job)

        case state
        when 'Unknown'
          ci_job.cancelled(github_check, output: output, agent: 'WatchDog')
          slack_notify_cancelled(ci_job)
        when 'Failed'
          ci_job.failure(github_check, output: output, agent: 'WatchDog')
          slack_notify_failure(ci_job)
        when 'Successful'
          ci_job.success(github_check, output: output, agent: 'WatchDog')
          slack_notify_success(ci_job)
        else
          puts 'Ignored'
        end

        build_summary(ci_job)
      end

      ##
      # Creates an output message for a CI job.
      #
      # @param [CiJob] ci_job The CI job to create the message for.
      # @return [Hash] The output message.
      def create_output_message(ci_job)
        url = "https://#{GitHubApp::Configuration.instance.ci_url}/browse/#{ci_job.job_ref}"

        {
          title: ci_job.name,
          summary: "Details at [#{url}](#{url})\nUnfortunately we were unable to access the execution results."
        }
      end

      ##
      # Builds a summary for a CI job.
      #
      # @param [CiJob] ci_job The CI job to build the summary for.
      def build_summary(ci_job)
        summary = Github::Build::Summary.new(ci_job, agent: 'WatchDog')
        summary.build_summary

        notify_if_execution_finished(ci_job.check_suite)
      end

      ##
      # Sends the Slack "execution finished" notification when the CheckSuite
      # is the PR's current execution and has finished.
      #
      # @param [CheckSuite] check_suite The CheckSuite to check.
      def notify_if_execution_finished(check_suite)
        return unless check_suite.pull_request.current_execution?(check_suite)
        return unless check_suite.finished?

        SlackBot.instance.execution_finished_notification(check_suite)
      end

      def slack_notify_success(job)
        SlackBot.instance.notify_success(job)
      end

      def slack_notify_failure(job)
        SlackBot.instance.notify_errors(job)
      end

      def slack_notify_cancelled(job)
        SlackBot.instance.notify_cancelled(job)
      end

      ##
      # Checks the stages of the CheckSuite and updates their status.
      def check_stages
        github_check = Github::Check.new(@check_suite)
        @logger.info ">>> @result: #{@result.inspect}"
        return unless @result.is_a?(Hash)
        return if @result.empty? or @result['status-code']&.between?(400, 500)

        @result.dig('stages', 'stage')&.each do |stage|
          check_stage(stage, github_check)
        end
      end

      # An error on one job (e.g. a GitHub update refused) must not keep the others, and the stage summaries
      # built after them, from being updated: that job stays open and the next run reads it again.
      def check_stage(stage, github_check)
        stage.dig('results', 'result')&.each do |result|
          ci_job = CiJob.find_by(job_ref: result['buildResultKey'], check_suite_id: @check_suite.id)

          update_stage_status(ci_job, result, github_check)
        rescue StandardError => e
          @failed_updates << ci_job.id if ci_job
          @logger.error ">>> Updating #{result['buildResultKey']} failed: #{e.class} #{e.message}"
        end
      end

      ##
      # Fetches the CI execution status for the CheckSuite.
      def fetch_ci_execution
        @result = get_status(@check_suite.bamboo_ci_ref)
      end
    end
  end
end
