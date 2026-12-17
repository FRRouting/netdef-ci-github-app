#  SPDX-License-Identifier: BSD-2-Clause
#
#  app_version.rb
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")
#
#  frozen_string_literal: true

require 'open3'

# The deploy (Ansible) writes the git tag of the release into VERSION; a checkout without it (development) asks git.
module AppVersion
  ROOT = File.expand_path('../..', __dir__)
  VERSION_FILE = File.join(ROOT, 'VERSION')
  UNKNOWN = 'unknown'

  def self.current
    @current ||= from_file || from_git || UNKNOWN
  end

  def self.reset!
    @current = nil
  end

  def self.from_file
    return unless File.file?(VERSION_FILE)

    value = File.read(VERSION_FILE).strip
    value.empty? ? nil : value
  end

  def self.from_git
    output, status = Open3.capture2e('git', '-C', ROOT, 'describe', '--tags', '--always')
    status.success? && !output.strip.empty? ? output.strip : nil
  rescue SystemCallError
    nil
  end
end
