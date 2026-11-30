#  SPDX-License-Identifier: BSD-2-Clause
#
#  action.rb
#  Part of NetDEF CI System
#
#  This class handles the build action for a given CheckSuite.
#  It creates summaries, jobs, and timeout workers for the CheckSuite.
#
#  Methods:
#  - initialize(check_suite, github, jobs, logger_level: Logger::INFO): Initializes the Action class with the
#    given parameters.
#  - create_summary(rerun: false): Creates a summary for the CheckSuite, including jobs and timeout workers.
#
#  Example usage:
#    Github::Build::Action.new(check_suite, github, jobs).create_summary
#
#  Copyright (c) 2023 by
#  Network Device Education Foundation, Inc. ("NetDEF")
#
#  frozen_string_literal: true

require_relative 'jobs_without_webhook'

module Github
  module Build
    class Action
      # Output of a stage that has not started yet. Also used by Build::Retry when it enqueues stages again.
      def self.stage_output(stage)
        url = "https://#{GitHubApp::Configuration.instance.ci_url}/browse/#{stage.check_suite.bamboo_ci_ref}"

        { title: "#{stage.name} summary", summary: "Uninitialized stage\nDetails at [#{url}](#{url})" }
      end

      ##
      # Initializes the Action class with the given parameters.
      #
      # @param [CheckSuite] check_suite The CheckSuite to handle.
      # @param [Github::Check] github The Github::Check instance to use.
      # @param [Array] jobs The jobs to create for the CheckSuite.
      # @param [Integer] logger_level The logging level to use (default: Logger::INFO).
      def initialize(check_suite, github, jobs, name, logger_level: Logger::INFO)
        @check_suite = check_suite
        @github = github
        @jobs = jobs
        @loggers = []
        @stages_config = StageConfiguration.order(:position, :id)
        @name = name

        %w[github_app.log github_build_action.log].each do |filename|
          @loggers << GithubLogger.instance.create(filename, logger_level)
        end
        @loggers << GithubLogger.instance.create("pr#{@check_suite.pull_request.github_pr_id}.log", logger_level)

        logger(Logger::WARN, ">>>> Building action to CheckSuite: #{@check_suite.inspect}")
      end

      ##
      # Creates a summary for the CheckSuite, including jobs and timeout workers.
      #
      # @param [Boolean] rerun Indicates if the jobs should be rerun (default: false).
      # @param [Boolean] resume Completes a summary that an earlier attempt left half done:
      #   existing stages only get what they are missing and existing CI jobs are kept.
      def create_summary(rerun: false, resume: false)
        logger(Logger::INFO, "SUMMARY #{@stages_config.inspect}")

        Github::Build::SkipOldTests.new(@check_suite).skip_old_tests

        @stages_config.each do |stage_config|
          resume ? resume_check_run_stage(stage_config) : create_check_run_stage(stage_config)
        end

        logger(Logger::INFO, "@jobs - #{@jobs.inspect}")
        create_jobs(rerun, resume)
        create_timeout_worker
        start_jobs_without_webhook
      end

      private

      ##
      # Creates jobs for the CheckSuite.
      #
      # @param [Boolean] rerun Indicates if the jobs should be rerun.
      # @param [Boolean] resume Skips jobs already created by an earlier attempt.
      def create_jobs(rerun, resume)
        @jobs.each do |job|
          next if resume and CiJob.exists?(check_suite: @check_suite, job_ref: job[:job_ref])

          ci_job = create_ci_job(job)

          next if ci_job.nil?

          if rerun
            next unless ci_job.stage.configuration.can_retry?

            url = "https://#{GitHubApp::Configuration.instance.ci_url}/browse/#{ci_job.job_ref}"
            ci_job.enqueue(@github, { title: ci_job.name, summary: "Details at [#{url}](#{url})" })
          else
            ci_job.create_check_run
          end

          stage_with_start_in_progress(ci_job)
        end
      end

      ##
      # Creates a timeout worker for the CheckSuite, unless one is already pending:
      # a resumed setup runs create_summary again and must not start a second timeout chain.
      def create_timeout_worker
        return if timeout_worker_pending?

        logger(Logger::INFO, "CiJobStatus::Update: TimeoutExecution for '#{@check_suite.id}'")

        TimeoutExecution
          .delay(run_at: 30.minute.from_now.utc, queue: 'timeout_execution')
          .timeout(@check_suite.id)
      end

      def timeout_worker_pending?
        DelayedJobLookup.pending(queue: 'timeout_execution', method: :timeout, first_arg: @check_suite.id).exists?
      end

      ##
      # Starts the stage in progress if configured to do so.
      #
      # @param [CiJob] ci_job The CI job to start in progress.
      def stage_with_start_in_progress(ci_job)
        return unless !ci_job.stage.nil? and ci_job.stage.configuration.start_in_progress?

        ci_job.in_progress(@github)
        ci_job.stage.in_progress(@github, output: {})
      end

      ##
      # Creates a CI job for the given job parameters.
      #
      # @param [Hash] job The job parameters.
      # @return [CiJob, nil] The created CI job or nil if the stage configuration is not found.
      def create_ci_job(job)
        stage_config = StageConfiguration.find_by(bamboo_stage_name: job[:stage])

        return if stage_config.nil?

        stage = Stage.find_by(check_suite: @check_suite, name: stage_name(stage_config))

        logger(Logger::INFO, "create_jobs - #{job.inspect} -> #{stage.inspect}")

        @jobs_created = true
        CiJob.create(check_suite: @check_suite, name: job[:name], job_ref: job[:job_ref], stage: stage)
      end

      # Telling which jobs lack the webhook reads the plan's Bamboo Specs, which can take seconds, and this runs
      # inside the GitHub webhook: new jobs are checked in a Delayed Job. A resumed setup whose jobs all exist
      # does not read the plan again and only restarts the polling of the jobs already known.
      def start_jobs_without_webhook
        return Github::Build::JobsWithoutWebhook.detect_later(@check_suite) if @jobs_created

        Github::Build::JobsWithoutWebhook.schedule(@check_suite)
      end

      ##
      # Creates a check run stage for the given stage configuration.
      #
      # @param [StageConfiguration] stage_config The stage configuration.
      def create_check_run_stage(stage_config)
        logger(Logger::INFO, "create_check_run_stage - #{stage_config.github_check_run_name} - #{@name}")
        stage = Stage.find_by(name: stage_name(stage_config), check_suite_id: @check_suite.id)

        return create_stage(stage_config) if stage.nil?
        return unless stage.configuration.can_retry?

        logger(Logger::INFO, ">>> Enqueued #{stage.inspect}")

        stage.enqueue(@github, output: initial_output(stage))
      end

      ##
      # Creates the stage, or finishes the GitHub side of a stage an earlier attempt created.
      #
      # @param [StageConfiguration] stage_config The stage configuration.
      def resume_check_run_stage(stage_config)
        stage = Stage.find_by(name: stage_name(stage_config), check_suite_id: @check_suite.id)

        return create_stage(stage_config) if stage.nil?

        stage.enqueue(@github, output: stage_output(stage)) if stage.check_ref.nil?
        # Bamboo may have finished (or a failure cancelled) the stage while the resume was waiting.
        stage.in_progress(@github) if stage_config.start_in_progress? and stage.queued?
      end

      ##
      # Creates a new stage for the given stage configuration.
      #
      # @param [StageConfiguration] stage_config The stage configuration.
      # @return [Stage] The created stage.
      def create_stage(stage_config)
        name = stage_name(stage_config)

        stage =
          Stage.create(check_suite: @check_suite,
                       configuration: stage_config,
                       status: 'queued',
                       name: name)

        stage.enqueue(@github, output: stage_output(stage))
        stage.in_progress(@github) if stage_config.start_in_progress?

        stage
      end

      def stage_output(stage)
        self.class.stage_output(stage)
      end

      ##
      # Generates the initial output for a CI job.
      #
      # @param [CiJob] ci_job The CI job.
      # @return [Hash] The initial output.
      def initial_output(ci_job)
        output = { title: '', summary: '' }
        url = "https://#{GitHubApp::Configuration.instance.ci_url}/browse/#{ci_job.check_suite.bamboo_ci_ref}"

        output[:title] = "#{ci_job.name} summary"
        output[:summary] = "Details at [#{url}](#{url})"

        output
      end

      # Counts the repository's plans, not the pull request's: plans move to whichever pull request was
      # built last, and the name of a stage must not change between executions of the same pull request.
      def stage_name(stage_config)
        return stage_config.github_check_run_name if @name.blank?
        return stage_config.github_check_run_name unless GitHubApp::Configuration.instance.multi_plan?
        return stage_config.github_check_run_name if repository_plans_count == 1

        "#{stage_config.github_check_run_name} - #{@name}"
      end

      def repository_plans_count
        @repository_plans_count ||= Plan.where(github_repo_name: @check_suite.pull_request.repository).count
      end

      ##
      # Logs a message with the given severity.
      #
      # @param [Integer] severity The severity level.
      # @param [String] message The message to log.
      def logger(severity, message)
        @loggers.each do |logger_object|
          logger_object.add(severity, message)
        end
      end
    end
  end
end
